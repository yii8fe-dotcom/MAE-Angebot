"""Regression tests for catalogue-batched review, retry, budget and export fixes.

All provider traffic is simulated with the offline SDK fakes; no Copilot package is used.
"""

import io
import json
import re
import sys
import types
import zipfile
from types import SimpleNamespace

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.retrieval import review_source_fingerprint
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_failures import (
    ProviderTaskError,
    provider_failure_reason,
    transient_error,
)
from app.domain.assessment_validation import validate_assessment
from app.domain.models import Evidence, Result, now
from app.domain.processing_issues import open_issues
from tests.application.analysis.pipeline.test_catalogue_comparison import (
    FakeClient,
    execute,
    project_fixture,
)


@pytest.fixture(autouse=True)
def offline_sdk(monkeypatch):
    """The comparison session imports one SDK type; provide it only when absent."""
    try:
        import copilot.generated.rpc  # noqa: F401
    except ImportError:
        package = types.ModuleType("copilot")
        generated = types.ModuleType("copilot.generated")
        rpc = types.ModuleType("copilot.generated.rpc")

        class PermissionDecisionReject:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        rpc.PermissionDecisionReject = PermissionDecisionReject
        package.generated, generated.rpc = generated, rpc
        for name, module in (
            ("copilot", package),
            ("copilot.generated", generated),
            ("copilot.generated.rpc", rpc),
        ):
            monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(
        "app.application.analysis.tasks.comparison_sessions.retry_delay", lambda *_: 0
    )


def usage(session, output, *, reasoning=0, finish_reason="stop"):
    session.options["on_event"](
        SimpleNamespace(
            type=SimpleNamespace(value="assistant.usage"),
            data=SimpleNamespace(
                model="offline-model",
                reasoning_effort="high",
                input_tokens=3000,
                output_tokens=output,
                reasoning_tokens=reasoning,
                cache_read_tokens=0,
                finish_reason=finish_reason,
            ),
        )
    )


def human_result(project, requirement_id, status, evidence, prior=None):
    """Exactly what PUT /results/review stores (app/routes/analysis.py)."""
    result = Result(
        requirement_id=requirement_id,
        supplier_id="supplier-0",
        status=status,
        rationale="Fachlich geprüft.",
        evidence=evidence,
        mode=prior.mode if prior else "copilot",
        model=prior.model if prior else "human-review",
        reviewed_at=now(),
        reviewer="Prüferin",
        input_fingerprint=prior.input_fingerprint if prior else "",
        prompt_version=prior.prompt_version if prior else "human-review-v1",
        review_source_fingerprint=review_source_fingerprint(project, requirement_id, "supplier-0"),
    )
    validate_assessment(result, project, "supplier-0")
    return result


# Finding 1: human reviews are authoritative in the batched comparison and scoring.


def test_human_review_for_failed_pair_survives_resume_and_resolves_issue(tmp_path):
    project, store = project_fixture(10), ProjectStore(tmp_path)

    async def invalid_r002(session, request, response):
        for row in response["results"]:
            if row["requirement_id"] == "r002":
                row["status"] = "invented-status"
        return response

    execute(project, FakeClient(invalid_r002), store)
    assert {i.requirement_id for i in open_issues(project)} == {"r002"}
    review = human_result(
        project,
        "r002",
        "not_fulfilled",
        [Evidence(document_id="offer-0", section_id="s1", quote="Yes.")],
    )
    project.results.append(review)
    store.save(project)
    client = FakeClient()
    execute(project, client, store)
    assert client.calls == []
    kept = next(r for r in project.results if r.requirement_id == "r002")
    assert (kept.status, kept.reviewer) == ("not_fulfilled", "Prüferin")
    assert kept.model == "human-review"
    assert not open_issues(project)


def test_human_review_citing_reference_is_kept_and_scoreable(tmp_path):
    project, store = project_fixture(10), ProjectStore(tmp_path)
    execute(project, FakeClient(), store)
    prior = next(r for r in project.results if r.requirement_id == "r001")
    review = human_result(
        project,
        "r001",
        "not_fulfilled",
        [
            Evidence(document_id="reference", section_id="ref-section", quote="target ten."),
            Evidence(document_id="offer-0", section_id="s1", quote="Yes."),
        ],
        prior,
    )
    project.results = [r for r in project.results if r.requirement_id != "r001"] + [review]
    store.save(project)
    client = FakeClient()
    execute(project, client, store)
    assert client.calls == []
    kept = next(r for r in project.results if r.requirement_id == "r001")
    assert (kept.status, kept.reviewer) == ("not_fulfilled", "Prüferin")


def test_review_bound_to_changed_reference_cannot_fall_back_to_machine_receipt(tmp_path):
    project, store = project_fixture(3), ProjectStore(tmp_path)
    execute(project, FakeClient(), store)
    reviewed = project.results[0]
    reviewed.reviewer = "Prüferin"
    reviewed.reviewed_at = now()
    reviewed.review_source_fingerprint = review_source_fingerprint(
        project, reviewed.requirement_id, reviewed.supplier_id
    )
    project.documents[0].revision += 1
    client = FakeClient()
    execute(project, client, store)
    assert len(client.calls) == 1
    assert [r["id"] for r in client.calls[0][1]["source_data"]["requirements"]] == [
        reviewed.requirement_id
    ]
    assert all(r.reviewed_at is None for r in project.results)


def test_batched_scoring_accepts_reference_quote_of_human_review_only():
    from app.application.evaluation.scoring import _payload
    from tests.application.evaluation.test_scoring import project_fixture as scoring_fixture

    project = scoring_fixture()
    project.run.analysis_mode = "catalogue_batched"
    result = next(r for r in project.results if r.supplier_id == "a")
    result.evidence = [
        Evidence(document_id="ref", section_id="s1", quote="at most 10 seconds"),
        *result.evidence,
    ]
    with pytest.raises(ValueError, match="unzulässigen"):
        _payload(project, project.matrix.criteria[0])
    result.reviewed_at, result.reviewer = now(), "Prüfer"
    payload = _payload(project, project.matrix.criteria[0])
    quoted = next(s for s in payload["suppliers"] if s["supplier_id"] == "a")["results"][0]
    assert quoted["evidence"][0]["document_id"] == "ref"


def test_missing_catalogue_keeps_human_reviews(tmp_path):
    project, store = project_fixture(3), ProjectStore(tmp_path)
    execute(project, FakeClient(), store)
    review = human_result(
        project,
        "r000",
        "fulfilled",
        [Evidence(document_id="offer-0", section_id="s1", quote="Yes.")],
    )
    project.results = [review]
    project.analysis.comparison_plan = None
    execute(project, FakeClient(), store)
    assert project.results == [review]


# Finding 2: a provider-truncated answer is split instead of repeated at full size.


def test_truncated_answer_is_split_instead_of_repeated(tmp_path):
    sizes = []

    async def capped_output(session, request, response):
        count = len(request["source_data"]["requirements"])
        sizes.append(count)
        if count > 6:
            usage(session, 12000, finish_reason="length")
            text = json.dumps(response)
            return text[: len(text) // 2]
        usage(session, 600 * count)
        return response

    project = project_fixture(20)
    execute(project, FakeClient(capped_output, telemetry=False), ProjectStore(tmp_path))
    assert len(project.results) == 20 and not open_issues(project)
    assert sizes[:3] == [10, 5, 5]


# Finding 3: an item-recoverable provider failure is retried, not fatal for the run.


@pytest.mark.parametrize(
    "message",
    [
        "HTTP 504 Gateway Timeout",
        "stream disconnected before completion",
        "peer closed connection without sending complete message body",
        "request timed out",
    ],
)
def test_single_recoverable_provider_failure_is_retried(tmp_path, message):
    assert transient_error(Exception(message))
    raised = []

    async def one_failure(session, request, response):
        if len(session.owner.calls) == 2 and not raised:
            raised.append(True)
            raise RuntimeError(message)
        return response

    project, client = project_fixture(30, 2), FakeClient(one_failure)
    execute(project, client, ProjectStore(tmp_path))
    assert len(project.results) == 60 and not open_issues(project)


@pytest.mark.parametrize(
    "message",
    [
        "HTTP 401 unauthorized",
        "HTTP 403 forbidden",
        "unauthorized: stream disconnected",
        "monthly quota exceeded; HTTP 504",
        "HTTP 407 proxy authentication required; request timed out",
    ],
)
def test_auth_and_quota_failures_stay_unretried(message):
    assert provider_failure_reason(Exception(message)) in {"auth", "proxy_auth", "quota"}
    assert not transient_error(Exception(message))


# Finding 4: output demand uses an average, is capped and never churns a healthy session.


@pytest.mark.parametrize("correction_output", [20000, 130000])
def test_one_row_reasoning_overhead_does_not_split_or_rotate(tmp_path, correction_output):
    calls = []

    async def behavior(session, request, response):
        if len(session.owner.calls) == 1:
            response["results"][4]["evidence"][0]["quote"] = "Invented."
        correction = request["task"] == "comparison_batch_correction"
        usage(session, correction_output if correction else 2000)
        calls.append(len(request["source_data"]["requirements"]))
        return response

    project, client = project_fixture(40), FakeClient(behavior, telemetry=False)
    execute(project, client, ProjectStore(tmp_path))
    assert len(project.results) == 40 and not open_issues(project)
    assert calls == [10, 1, 10, 10, 10]
    assert len(client.sessions) == 1


def test_oversized_packet_splits_without_closing_the_open_session(tmp_path):
    from app.application.analysis.pipeline.catalogue_comparison import requirement_payload
    from app.application.analysis.pipeline.offer_parts import offer_projection
    from app.application.analysis.tasks.comparison_sessions import SupplierConversation

    project, store = project_fixture(20), ProjectStore(tmp_path)
    for requirement in project.requirements[10:]:
        requirement.text += " Explicit additional property." * 150
    store.save(project)
    conversation = SupplierConversation(
        StructuredTaskRunner(project, FakeClient(), store),
        "supplier-0",
        offer_projection(project.documents[1:]),
        "test",
    )
    long_ten = [requirement_payload(r) for r in project.requirements[10:]]
    project.run.job_input_tokens = conversation._prompt(long_ten, False, [], True)[1] - 1
    client = FakeClient(telemetry=False)
    execute(project, client, store)
    assert len(project.results) == 20
    assert [len(r["source_data"]["requirements"]) for _, r in client.calls] == [10, 5, 5]
    # The first half still fits the open session; only real history growth rotates it.
    sessions = list(project.analysis.comparison_sessions.values())
    assert [len(s.requirement_ids) for s in sessions] == [15, 5]
    assert "offer_documents" not in client.calls[1][1]["source_data"]


# Finding 5: an outage stops dispatch visibly instead of retrying every packet.


def test_provider_outage_stops_dispatch_and_marks_unstarted_pairs(tmp_path):
    async def outage(session, request, response):
        raise TimeoutError()

    project, client = project_fixture(100, 2), FakeClient(outage)
    with pytest.raises(ProviderTaskError) as caught:
        execute(project, client, ProjectStore(tmp_path))
    assert not caught.value.recoverable_for_item
    assert "angehalten" in str(caught.value)
    # Three packets (each with three bounded attempts) instead of 20 packets.
    assert len(client.calls) <= 12
    reasons = {i.reason for i in open_issues(project)}
    assert "Vergleich wegen wiederholter Providerfehler nicht gestartet." in reasons


def test_successful_packet_resets_outage_counter(tmp_path):
    async def every_other_packet(session, request, response):
        if request["source_data"]["requirements"][0]["id"] in {"r000", "r020", "r040"}:
            raise TimeoutError()
        return response

    project, client = project_fixture(60), FakeClient(every_other_packet)
    execute(project, client, ProjectStore(tmp_path))
    assert len(project.results) == 30
    assert {i.reason for i in open_issues(project)} == {
        "Vergleich nach begrenzten Provider-Wiederholungen nicht möglich."
    }


# Finding 7: exported tables are valid Excel tables without overlapping sheet filters.


def test_export_tables_have_data_rows_and_no_overlapping_sheet_filter():
    from openpyxl import load_workbook

    from app.adapters.outbound.reporting.exports import export_workbook
    from app.adapters.outbound.reporting.report_contract import validate_contract
    from app.application.workflow.demo import create_demo

    data = export_workbook(create_demo())
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            if name.startswith("xl/tables/"):
                table = archive.read(name).decode()
                ref = re.search(r'<table[^>]* ref="[A-Z]+(\d+):[A-Z]+(\d+)"', table)
                assert int(ref.group(2)) > int(ref.group(1)), name
            if name.startswith("xl/worksheets/sheet"):
                sheet = archive.read(name).decode()
                assert not ("<autoFilter" in sheet and "<tablePart" in sheet), name
    validate_contract(load_workbook(io.BytesIO(data)), matrix=False)


# Finding 8: context-length failures are not reported as access denials.


@pytest.mark.parametrize(
    "message,expected",
    [
        ("This model's maximum context length is 128000 tokens", "Dokumentumfang"),
        ("prompt token count of 140000 exceeds the limit of 128000", "Dokumentumfang"),
        ("context_length_exceeded", "Dokumentumfang"),
        ("HTTP 401", "lehnt den Zugriff"),
        ("403 Forbidden", "lehnt den Zugriff"),
        ("invalid token", "lehnt den Zugriff"),
        ("Bad credentials", "lehnt den Zugriff"),
        ("streamed 5 tokens then the request failed", "fehlgeschlagen"),
        ("context canceled", "fehlgeschlagen"),
    ],
)
def test_friendly_error_classifies_context_before_access(message, expected):
    from app.adapters.outbound.copilot.copilot_adapter import friendly_error

    assert expected in friendly_error(Exception(message))
