"""Rule evidence must never include rejected model/document data."""

import json

import pytest
from pydantic import ValidationError, create_model
from pydantic_core import PydanticCustomError

from app.domain.evidence_models import ReferenceResponse
from app.infrastructure.diagnostics.diagnostic_errors import error_evidence
from app.infrastructure.diagnostics.validation_details import (
    attach_validation_details,
    safe_validation_details,
)

PRIVATE = "PRIVATE_DOCUMENT_GITHUB_TOKEN_123"


def invalid_response(payload):
    try:
        ReferenceResponse.model_validate_json(payload)
    except ValidationError as error:
        return error
    raise AssertionError("Fixture must fail validation")


def test_schema_error_keeps_field_rule_and_code_owned_constraint_without_input():
    error = invalid_response(
        json.dumps(
            {
                "complete": True,
                "requirements": [
                    {
                        "title": "",
                        "text": PRIVATE,
                        "evidence": [{"document_id": PRIVATE, "section_id": PRIVATE, "quote": ""}],
                        "priority": PRIVATE,
                    }
                ],
            }
        )
    )
    evidence = attach_validation_details(error, ReferenceResponse)
    details = {entry["location"][-1]: entry for entry in evidence["details"]}
    title, quote, priority = (details[name] for name in ("title", "quote", "priority"))
    assert title["location"] == ["requirements", 0, "title"]
    assert title["rule"] == "string_too_short"
    assert title["schema_constraints"] == {"minLength": 1}
    assert quote["location"] == ["requirements", 0, "evidence", 0, "quote"]
    assert quote["schema_constraints"] == {"minLength": 1}
    assert priority["rule"] == "literal_error"
    graph = error_evidence(error)
    assert PRIVATE not in json.dumps(graph)
    assert graph["categories"] == ["validation"]
    assert graph["nodes"][0]["field_inventory"]["validation_details"] == "sanitized_retained"


@pytest.mark.parametrize(
    "text,rule",
    [
        ('{"complete":true,"requirements":[', "unexpected_end_list"),
        ('{"complete":true,"requirements":[]} trailing', "trailing_characters"),
        ('{"complete":true "requirements":[]}', "expected_object_separator"),
        ('{"complete":true,"requirements":[],}', "trailing_comma"),
    ],
)
def test_json_syntax_rule_and_coordinates_are_safe(text, rule):
    details = safe_validation_details(invalid_response(text), ReferenceResponse)
    item = details["details"][0]
    assert item["rule"] == "json_invalid"
    # Parser calls a JSON array a list; our exported enum uses array consistently.
    assert item["json_rule"] == rule.replace("_list", "_array")
    assert item["line"] == 1 and item["column"] > 0
    assert text not in json.dumps(details)


def test_unexpected_field_names_and_custom_schema_names_are_not_exported():
    error = invalid_response(json.dumps({"complete": True, "requirements": [], PRIVATE: PRIVATE}))
    details = safe_validation_details(error, ReferenceResponse)
    assert details["details"][0]["location"] == ["<redacted>"]
    assert details["details"][0]["rule"] == "extra_forbidden"
    assert details["complete"] is False
    assert PRIVATE not in json.dumps(details)
    unknown_schema = create_model(PRIVATE, **{PRIVATE: (int, ...)})
    try:
        unknown_schema.model_validate({})
    except ValidationError as custom:
        assert PRIVATE not in json.dumps(safe_validation_details(custom, unknown_schema))
    spoofed = create_model(
        PRIVATE, __module__="app.domain.evidence_models", **{PRIVATE: (int, ...)}
    )
    try:
        spoofed.model_validate({})
    except ValidationError as custom:
        assert PRIVATE not in json.dumps(safe_validation_details(custom, spoofed))


def test_unknown_custom_rules_and_context_are_removed():
    error = ValidationError.from_exception_data(
        "private",
        [
            {
                "type": PydanticCustomError(PRIVATE, "secret {value}", {"value": PRIVATE}),
                "loc": (PRIVATE,),
                "input": PRIVATE,
            }
        ],
    )
    result = safe_validation_details(error, ReferenceResponse)
    assert result["details"][0]["rule"] == "unknown_rule"
    assert not result["complete"]
    assert PRIVATE not in json.dumps(result)


def test_semantic_rule_is_exact_and_unknown_messages_never_become_transport_evidence():
    error = ValueError("Nicht verifizierbare Quellenstelle oder Quelle außerhalb des Pakets.")
    metadata = attach_validation_details(error, ReferenceResponse)
    assert metadata["details"][0]["rule"] == "citation_not_in_source_packet"
    assert metadata["details"][0]["location_precision"] == "rule_scope_not_exact_item"
    error = ValueError("HTTP 407 TLS CERT_HAS_EXPIRED " + PRIVATE)
    attach_validation_details(error, ReferenceResponse)
    report = error_evidence(error)
    assert report["categories"] == ["validation"] and report["codes"] == []
    assert report["nodes"][0]["validation"]["complete"] is False
    assert PRIVATE not in json.dumps(report)


def test_error_count_and_retained_details_are_bounded():
    error = invalid_response(
        json.dumps(
            {"complete": True, "requirements": [], **{f"{PRIVATE}{i}": PRIVATE for i in range(300)}}
        )
    )
    result = safe_validation_details(error, ReferenceResponse)
    assert result["error_count"] == 300
    assert result["retained_count"] == 0
    assert result["reason"] == "validation_error_count_limit"
    assert PRIVATE not in json.dumps(result)
    error = invalid_response(json.dumps({"complete": True, "requirements": [{}] * 20}))
    result = safe_validation_details(error, ReferenceResponse)
    assert result["retained_count"] == 32
    assert result["omitted_count"] > 0 and not result["complete"]


def test_wrapper_and_exception_group_preserve_sanitized_validation_node():
    original = invalid_response('{"complete":')
    attach_validation_details(original, ReferenceResponse)
    wrapper = ValueError("public failure")
    wrapper.__cause__ = original
    report = error_evidence(ExceptionGroup("private group", [wrapper, original]))
    details = [node for node in report["nodes"] if "validation" in node]
    assert len(details) == 1
    assert details[0]["validation"]["details"][0]["json_rule"] == "unexpected_end_value"
