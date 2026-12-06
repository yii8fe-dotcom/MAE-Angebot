import asyncio
import json
import socket
import ssl
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.infrastructure.diagnostics.diagnostic_errors import (
    MAX_EDGES,
    MAX_FRAGMENTS,
    MAX_NODES,
    error_evidence,
    sdk_error_evidence,
    technical_message,
)

PRIVATE = "CONFIDENTIAL_DOCUMENT_TOKEN_SENTINEL"


def assert_private(report):
    text = json.dumps(report)
    for secret in (
        PRIVATE,
        "private.example.corp",
        "PrivatePerson",
        "PrivateOffer.pdf",
        "sk-secret-key",
        "Bearer ",
        "password",
        "customer-secret",
    ):
        assert secret not in text


@pytest.mark.parametrize(
    ("error", "category"),
    [
        (TimeoutError("Timeout after 150.0s waiting for session.idle"), "application_timeout"),
        (TimeoutError(PRIVATE), "timeout"),
        (ConnectionResetError(PRIVATE), "connection_reset"),
        (BrokenPipeError(PRIVATE), "connection_reset"),
        (ConnectionRefusedError(PRIVATE), "connection_refused"),
        (ConnectionAbortedError(PRIVATE), "connection_aborted"),
        (socket.gaierror(), "dns"),
        (ssl.SSLError(PRIVATE), "tls"),
        (PermissionError(PRIVATE), "permission"),
        (asyncio.CancelledError(), "cancelled"),
        (RuntimeError("HTTP 407 " + PRIVATE), "proxy_auth"),
        (RuntimeError("HTTP 401 " + PRIVATE), "auth"),
        (RuntimeError("HTTP 403 " + PRIVATE), "auth"),
        (RuntimeError("HTTP 429 " + PRIVATE), "rate_limit"),
        (RuntimeError("HTTP 502 " + PRIVATE), "upstream_502"),
        (RuntimeError("HTTP 503 " + PRIVATE), "upstream_503"),
        (RuntimeError("HTTP 504 " + PRIVATE), "upstream_504"),
        (RuntimeError("ECONNRESET " + PRIVATE), "connection_reset"),
        (RuntimeError("os error 10054 " + PRIVATE), "connection_reset"),
        (RuntimeError("[WinError 10060] " + PRIVATE), "timeout"),
    ],
)
def test_technical_categories_do_not_require_saving_raw_messages(error, category):
    report = error_evidence(error)
    assert category in report["categories"]
    assert_private(report)


def test_safe_exact_message_and_fragments_are_explicitly_distinguished():
    message = "Timeout after 600s waiting for session.idle"
    exact = technical_message(message)
    assert exact["mode"] == "exact" and not exact["redacted"]
    assert exact["text"] == message
    fragment = technical_message(
        "Session error: " + message + "\nAuthorization: Bearer sk-secret-key"
    )
    assert fragment["mode"] == "recognized_fragments" and fragment["redacted"]
    assert fragment["text"] == message
    assert_private(fragment)
    unknown = technical_message("Server replied with " + PRIVATE)
    assert unknown["mode"] == "omitted" and unknown["text"] is None
    assert_private(unknown)


def test_messages_are_bounded_even_with_many_recognized_fragments():
    report = error_evidence(RuntimeError(("HTTP 407 ECONNRESET " * 10000) + PRIVATE))
    message = report["technical_message"]
    assert message["truncated"]
    assert len(message["fragments"]) <= MAX_FRAGMENTS
    assert len(report["nodes"][0]["classification_signals"]) <= MAX_FRAGMENTS + 1
    assert len(json.dumps(report)) < 12000
    assert_private(report)


def test_cause_and_suppressed_context_are_both_preserved():
    context, cause = RuntimeError("HTTP 407"), TimeoutError(PRIVATE)
    outer = ValueError(PRIVATE)
    outer.__cause__ = cause
    outer.__context__ = context
    outer.__suppress_context__ = True
    report = error_evidence(outer)
    nodes = {node["error_id"]: node for node in report["nodes"]}
    links = {edge["kind"]: edge for edge in report["edges"]}
    assert len(nodes) == 3
    assert links["context"]["suppressed"] is True
    assert nodes[links["cause"]["to"]]["type"] == "TimeoutError"
    assert nodes[links["context"]["to"]]["categories"] == ["proxy_auth"]
    assert set(report["categories"]) == {"proxy_auth", "timeout"}
    assert report["nodes"][0]["categories"] == ["unclassified"]
    assert_private(report)


def test_same_cause_and_context_target_has_two_edges_and_one_node():
    child = TimeoutError()
    outer = RuntimeError()
    outer.__cause__ = outer.__context__ = child
    report = error_evidence(outer)
    assert len(report["nodes"]) == 2
    assert {edge["kind"] for edge in report["edges"]} == {"cause", "context"}
    assert len({edge["to"] for edge in report["edges"]}) == 1


def test_parallel_equal_errors_are_independent_group_members():
    first, second = TimeoutError("socket timed out"), TimeoutError("socket timed out")
    group = ExceptionGroup(PRIVATE + " HTTP 407", [first, second])
    report = error_evidence(group)
    members = [edge for edge in report["edges"] if edge["kind"] == "group_member"]
    assert len(members) == 2
    assert members[0]["to"] != members[1]["to"]
    assert {edge["index"] for edge in members} == {0, 1}
    assert "proxy_auth" not in report["categories"]
    assert_private(report)


def test_suppressed_exception_group_keeps_other_parallel_error():
    first, second = TimeoutError(), ConnectionResetError()
    try:
        try:
            raise ExceptionGroup(PRIVATE, [first, second])
        except ExceptionGroup as group:
            raise group.exceptions[0] from None
    except TimeoutError as surfaced:
        report = error_evidence(surfaced)
    assert set(report["types"]) == {"TimeoutError", "ExceptionGroup", "ConnectionResetError"}
    assert {edge["kind"] for edge in report["edges"]} == {"context", "group_member"}
    assert set(report["categories"]) == {"timeout", "connection_reset"}
    assert_private(report)


def test_graph_cycles_depth_and_group_width_are_bounded():
    root, other = RuntimeError(), RuntimeError()
    root.__cause__, other.__context__ = other, root
    cycle = error_evidence(root)
    assert len(cycle["nodes"]) == 2 and len(cycle["edges"]) == 2
    error = RuntimeError()
    for _ in range(100):
        wrapper = RuntimeError()
        wrapper.__cause__ = error
        error = wrapper
    report = error_evidence(
        ExceptionGroup("bounded", [error, *[TimeoutError() for _ in range(200)]])
    )
    assert len(report["nodes"]) <= MAX_NODES
    assert len(report["edges"]) <= MAX_EDGES
    assert report["truncated"] and report["omitted_relations"] > 0


def test_stable_ids_follow_object_identity_across_wrapper_captures():
    identities = {}

    def identify(error):
        identities.setdefault(id(error), (error, str(uuid4())))
        return identities[id(error)][1]

    original = TimeoutError(PRIVATE)
    first = error_evidence(original, identify=identify)
    wrapper = ValueError()
    wrapper.__context__, wrapper.__suppress_context__ = original, True
    second = error_evidence(wrapper, identify=identify)
    assert first["root_error_id"] != second["root_error_id"]
    assert first["root_error_id"] in {node["error_id"] for node in second["nodes"]}
    independent = error_evidence(TimeoutError(PRIVATE), identify=identify)
    assert independent["root_error_id"] != first["root_error_id"]


def test_faulty_identity_callback_cannot_merge_parallel_errors():
    identifier = str(uuid4())
    report = error_evidence(
        ExceptionGroup("parallel", [TimeoutError(), TimeoutError()]),
        identify=lambda _error: identifier,
    )
    assert len({node["error_id"] for node in report["nodes"]}) == 3


def test_validation_data_is_never_inspected_or_misclassified():
    class ValidationError(ValueError):
        def __str__(self):
            raise AssertionError("validation input must not be rendered")

    error = ValidationError("HTTP 407 CERT_HAS_EXPIRED " + PRIVATE)
    report = error_evidence(error)
    assert report["categories"] == ["validation"]
    assert report["codes"] == []
    assert report["technical_message"]["reason"] == "validation_input_not_inspected"
    sdk = sdk_error_evidence({"errorType": "validation_error", "message": "HTTP 407 " + PRIVATE})
    assert sdk["categories"] == ["validation"]
    assert_private(report)
    assert_private(sdk)


def test_structured_errno_and_tls_details_preserve_technical_source():
    error = ssl.SSLCertVerificationError(1, "certificate verify failed " + PRIVATE)
    error.verify_code = 20
    error.verify_message = "unable to get local issuer certificate " + PRIVATE
    report = error_evidence(error)
    assert report["verify_code"] == 20
    assert report["nodes"][0]["source"]["origin"] == "python"
    assert (
        report["nodes"][0]["tls"]["verify_message"]["text"]
        == "unable to get local issuer certificate"
    )
    assert "tls" in report["categories"]
    assert_private(report)


def test_wrapped_root_scalars_do_not_overwrite_inner_status_or_codes():
    class JsonRpcError(Exception):
        __module__ = "copilot._jsonrpc"

    original = JsonRpcError("JSON-RPC Error -32603: HTTP 503 " + PRIVATE)
    original.code = -32603
    original.status_code = 503
    original.data = {"prompt": PRIVATE, "Authorization": "Bearer sk-secret-key"}
    wrapper = RuntimeError(PRIVATE)
    wrapper.__cause__ = original
    report = error_evidence(wrapper)
    assert "status_code" not in report
    inner = next(node for node in report["nodes"] if node["type"] == "JsonRpcError")
    assert inner["fields"]["code"] == -32603 and inner["fields"]["status_code"] == 503
    assert inner["source"] == {
        "kind": "python_exception",
        "origin": "copilot_sdk",
        "module": "copilot._jsonrpc",
    }
    assert_private(report)


def test_installed_sdk_process_exit_template_keeps_code_and_omits_stderr():
    class ProcessExitedError(Exception):
        __module__ = "copilot._jsonrpc"

    report = error_evidence(
        ProcessExitedError(
            "CLI process exited with code 3221225477\nstderr: C:/Users/PrivatePerson/PrivateOffer.pdf "
            + PRIVATE
        )
    )
    assert report["exit_code"] == 3221225477
    assert report["technical_message"]["text"] == "CLI process exited with code 3221225477"
    assert report["categories"] == ["runtime_exit"]
    assert_private(report)


def test_sdk_public_structured_fields_survive_without_untrusted_object_serialization():
    class EventData:
        error_type = "provider_error"
        message = "HTTP 407 proxy authentication required " + PRIVATE
        error_code = "ERR_PROXY_CONNECTION_FAILED"
        status_code = 407
        service_request_id = "req_" + uuid4().hex
        provider_call_id = str(uuid4())
        eligible_for_auto_switch = False
        remediation = "sign_in"
        url = "https://api.githubcopilot.com/chat/completions?token=sk-secret-key"

        @property
        def stack(self):
            raise AssertionError("SDK raw stack must not be traversed")

        def __str__(self):
            raise AssertionError("SDK event must not be stringified")

    report = sdk_error_evidence(EventData())
    assert report["source"]["kind"] == "sdk_event"
    assert report["status_code"] == 407
    assert report["error_type"] == "provider_error"
    assert report["error_code"] == "ERR_PROXY_CONNECTION_FAILED"
    assert report["service_request_id"] == EventData.service_request_id
    assert report["provider_call_id"] == EventData.provider_call_id
    assert report["eligible_for_auto_switch"] is False
    assert report["remediation"] == "sign_in"
    assert report["service_host"] == "api.githubcopilot.com"
    assert set(report["categories"]) == {"proxy_auth", "proxy"}
    assert_private(report)


def test_sdk_wire_fields_unknown_codes_names_and_private_url_are_filtered():
    identifier = str(uuid4())
    report = sdk_error_evidence(
        {
            "errorType": PRIVATE,
            "message": PRIVATE,
            "errorCode": "ERR_" + PRIVATE,
            "providerCallId": "sk-secret-key",
            "serviceRequestId": "Bearer sk-secret-key",
            "statusCode": 504,
            "url": "https://user:password@private.example.corp/customer-secret",
            "stack": "C:\\Users\\PrivatePerson\\PrivateOffer.pdf " + PRIVATE,
            "prompt": PRIVATE,
            "headers": {"Authorization": "Bearer sk-secret-key"},
        },
        error_id=identifier,
    )
    assert report["error_id"] == identifier
    assert report["status_code"] == 504 and report["categories"] == ["upstream_504"]
    assert report["error_type_redacted"] and report["error_code_redacted"]
    assert "provider_call_id" not in report and "service_request_id" not in report
    assert "service_host" not in report
    assert_private(report)


def test_only_explicit_strict_ids_and_exact_public_hosts_are_retained():
    identifier = "req_" + uuid4().hex
    report = error_evidence(
        RuntimeError(
            "Request ID: " + identifier + " HTTP 502 "
            "https://api.individual.githubcopilot.com/path?private=customer-secret "
            "https://customer-secret.githubcopilot.com/private " + PRIVATE
        )
    )
    assert report["request_id"] == identifier
    assert report["service_host"] == "api.individual.githubcopilot.com"
    denied = error_evidence(
        RuntimeError("Request ID: sk-secret-key https://customer-secret.githubcopilot.com/private")
    )
    assert "request_id" not in denied and "service_host" not in denied
    assert_private(report)
    assert_private(denied)


def test_arbitrary_code_suffixes_and_dynamic_type_names_are_never_retained():
    error_class = type(PRIVATE, (RuntimeError,), {"__module__": "app." + PRIVATE})
    report = error_evidence(error_class("ERR_" + PRIVATE + " CERT_" + PRIVATE))
    assert report["types"] == ["Exception"] and report["codes"] == []
    assert report["nodes"][0]["type_name_redacted"]
    assert_private(report)


def test_bad_exception_property_and_str_keep_other_evidence():
    class BadError(TimeoutError):
        def __str__(self):
            raise RuntimeError(PRIVATE)

        @property
        def status_code(self):
            raise RuntimeError(PRIVATE)

    report = error_evidence(BadError())
    assert report["extraction_incomplete"]
    assert "timeout" in report["categories"]
    assert_private(report)


def test_source_files_lines_and_paths_are_not_read_or_copied():
    code = compile(
        "raise TimeoutError('" + PRIVATE + "')", "C:/Users/PrivatePerson/PrivateOffer.pdf", "exec"
    )
    try:
        exec(code, {"__name__": "untrusted_script"})  # noqa: S102 -- fixed test source, no external input
    except TimeoutError as error:
        report = error_evidence(error)
    assert report["stack"]
    assert all(frame["file"] == "external" for frame in report["stack"])
    assert_private(report)


def test_sdk_empty_and_unavailable_fields_never_interrupt_caller():
    class Unavailable:
        def __getattr__(self, _name):
            raise RuntimeError(PRIVATE)

    report = sdk_error_evidence(Unavailable())
    assert report["extraction_incomplete"]
    assert report["categories"] == ["unclassified"]
    assert_private(report)
    assert technical_message(SimpleNamespace(message=PRIVATE))["text"] is None


@pytest.mark.parametrize("token", ["UnknownIssuer", "Expired", "NotValidForName", "BadSignature"])
def test_rustls_certificate_enum_is_preserved_only_with_technical_context(token):
    report = error_evidence(
        RuntimeError(
            "error sending request for url (https://private.example.corp/customer-secret): "
            "client error (Connect): invalid peer certificate: " + token + " " + PRIVATE
        )
    )
    assert report["rustls_certificate_error"] == token
    assert token in report["codes"] and "tls" in report["categories"]
    assert "connect" in report["categories"] and "request_error" in report["categories"]
    assert_private(report)
    unrelated = error_evidence(RuntimeError("Document status " + token + " " + PRIVATE))
    assert token not in unrelated["codes"]
    assert_private(unrelated)


def test_rustls_debug_context_does_not_copy_private_hostnames_or_enum_payloads():
    report = sdk_error_evidence(
        SimpleNamespace(
            error_type="provider_error",
            message="reqwest::Error { kind: Request, source: "
            'InvalidCertificate(NotValidForNameContext { expected: "private.example.corp", '
            'presented: ["customer-secret"], secret: "' + PRIVATE + '" }) }',
        )
    )
    assert report["rustls_certificate_error"] == "NotValidForNameContext"
    assert "NotValidForNameContext" in report["codes"]
    assert_private(report)
    false_token = technical_message("InvalidCertificate(UnknownIssuer" + PRIVATE + ")")
    assert false_token["text"] is None


@pytest.mark.parametrize(
    ("code", "name"),
    [
        ("0x80090325", "SEC_E_UNTRUSTED_ROOT"),
        ("0X80090328", "SEC_E_CERT_EXPIRED"),
        ("0x80090322", "SEC_E_WRONG_PRINCIPAL"),
        ("0x80090331", "SEC_E_ALGORITHM_MISMATCH"),
    ],
)
def test_schannel_status_preserves_known_hex_and_symbol_only(code, name):
    report = error_evidence(RuntimeError("schannel: " + code + " " + PRIVATE))
    assert name in report["codes"] and code.lower() in report["codes"]
    assert report["categories"] == ["tls"]
    assert_private(report)
    event = sdk_error_evidence(
        {"errorType": "provider_error", "errorCode": code, "message": PRIVATE}
    )
    assert event["error_code"] == name and event["categories"] == ["tls"]
    assert_private(event)


@pytest.mark.parametrize("code", [0x80090325, 0x80090325 - 2**32])
def test_schannel_signed_or_unsigned_hresult_is_classified(code):
    error = OSError(PRIVATE)
    error.hresult = code
    report = error_evidence(error)
    assert report["hresult"] == code
    assert report["schannel_hresult"] == "0x80090325"
    assert "SEC_E_UNTRUSTED_ROOT" in report["codes"]
    assert report["categories"] == ["tls"]
    assert_private(report)


def test_unknown_schannel_names_and_hex_payloads_are_omitted():
    report = error_evidence(RuntimeError("SEC_E_" + PRIVATE + " 0xdeadbeef 0x80090325_" + PRIVATE))
    assert report["codes"] == []
    assert report["technical_message"]["text"] is None
    assert_private(report)


@pytest.mark.parametrize(
    "phrase", ["TLS handshake EOF", "TLS handshake timeout", "TLS handshake timed out"]
)
def test_tls_handshake_specific_fragment_is_kept_without_arbitrary_context(phrase):
    report = error_evidence(RuntimeError(phrase + " at private.example.corp " + PRIVATE))
    assert "tls" in report["categories"]
    assert phrase.lower() in report["technical_message"]["text"]
    assert_private(report)


def test_rust_tls_validation_payload_is_still_not_inspected():
    class ValidationError(ValueError):
        pass

    report = error_evidence(
        ValidationError(
            "invalid peer certificate: UnknownIssuer SEC_E_UNTRUSTED_ROOT 0x80090325 " + PRIVATE
        )
    )
    assert report["categories"] == ["validation"] and report["codes"] == []
    assert_private(report)
