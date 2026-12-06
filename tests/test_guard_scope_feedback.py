import asyncio
from types import SimpleNamespace

import pytest

from app.application.analysis.pipeline.positive_safety import scan_remaining, validate_safety
from app.domain.evidence_models import SafetyResponse


@pytest.mark.parametrize(
    "returned,missing,unexpected,duplicates",
    [
        (["offer-a", "offer-b", "reference-context"], [], ["reference-context"], []),
        (["offer-a"], ["offer-b"], [], []),
        (["offer-a", "offer-b", "offer-a"], [], [], ["offer-a"]),
    ],
)
def test_guard_scope_mismatch_names_exact_correction(returned, missing, unexpected, duplicates):
    fragments = [SimpleNamespace(id="offer-a"), SimpleNamespace(id="offer-b")]
    response = SafetyResponse(complete=True, reviewed_fragment_ids=returned, concerns=[])
    with pytest.raises(ValueError) as caught:
        validate_safety(response, fragments)
    feedback = caught.value.validation_feedback[0]
    assert feedback["field"] == ["reviewed_fragment_ids"]
    assert feedback["rule"] == "exact_partition"
    assert feedback["constraints"] == {
        "id_source": "source_fragments[*].id",
        "expected_ids": ["offer-a", "offer-b"],
        "missing_ids": missing,
        "unexpected_ids": unexpected,
        "duplicate_ids": duplicates,
    }


def test_guard_original_scope_remains_strict_and_order_independent():
    fragments = [SimpleNamespace(id="offer-a"), SimpleNamespace(id="offer-b")]
    validate_safety(
        SafetyResponse(complete=True, reviewed_fragment_ids=["offer-b", "offer-a"], concerns=[]),
        fragments,
    )


def test_guard_request_distinguishes_review_scope_from_reference_context(monkeypatch):
    from app.application.analysis.pipeline import positive_safety

    covered = []
    monkeypatch.setattr(
        positive_safety, "record_coverage", lambda *args: covered.append(args[2].id)
    )

    class Fragment:
        def __init__(self, identifier):
            self.id = identifier

        def model_dump(self):
            return {"id": self.id, "text": "Unchanged original offer text."}

    class Runner:
        project = object()
        store = object()

        async def run(self, kind, instruction, payload, schema, validate):
            assert kind == "positive_safety"
            assert payload["review_scope_fragment_ids"] == ["offer-a", "offer-b"]
            assert payload["requirement"]["reference_context"] == [
                {"id": "reference-context", "text": "Applicable original requirement."}
            ]
            # A model must attest only the explicit scope while retaining all context.
            response = schema(
                complete=True,
                reviewed_fragment_ids=payload["review_scope_fragment_ids"],
                concerns=[],
            )
            validate(response)
            return response, "guard-job"

    requirement = {
        "id": "requirement",
        "reference_context": [
            {"id": "reference-context", "text": "Applicable original requirement."}
        ],
    }
    response = asyncio.run(
        scan_remaining(
            Runner(), requirement, "supplier", [Fragment("offer-a"), Fragment("offer-b")]
        )
    )
    assert response.complete
    assert covered == ["offer-a", "offer-b"]
