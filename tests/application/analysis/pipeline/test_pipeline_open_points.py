"""Offline regressions for strict rules, independent failures and original context."""

import asyncio
import json
from collections import Counter
from copy import deepcopy
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.comparison_resolution import (
    resolve_comparison,
    validate_resolution,
)
from app.application.analysis.pipeline.document_structure import SourceBundle, source_units
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.analysis.tasks.task_prompts import TaskBudget, make_prompt
from app.application.evaluation.scoring import PointResponse, _payload, propose_scores
from app.domain.evidence_models import (
    AtomicRequirementRecord,
    ClaimDraft,
    ComparisonResolution,
    ConditionPacket,
    DocumentGroup,
    DocumentStructurePlan,
    SafetyConcern,
    SafetyResponse,
    SourceCitation,
)
from app.domain.model_policy import resolve_budgets
from app.domain.models import Run, Section
from app.domain.processing_issues import open_issues
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.response_validation import json_content
from tests.application.evaluation.test_scoring import Client, project_fixture


@pytest.mark.parametrize("split_for_budget", [False, True])
def test_reference_context_combines_sources_and_keeps_only_relevant_context(
    tmp_path, split_for_budget
):
    from app.application.analysis.pipeline.comparison_pass import (
        collect_reference_context,
        reference_context_bundles,
        selected_bundles,
    )
    from app.application.analysis.prompts.prompt_registry import REFERENCE_CONTEXT
    from app.domain.evidence_models import ReferenceContextResponse

    async def scenario():
        project = project_fixture()
        document = project.documents[0]
        document.sections = [
            Section(id="intro", label="Geltung", text="Nur nach schriftlicher Freigabe."),
            Section(id="wanted", label="Pflicht", text="Montage und Inbetriebnahme. " * 100),
            Section(id="unrelated", label="Anderes", text="Unabhängiges Wartungsthema. " * 100),
        ]
        sources = list(source_units(document).values())
        context, primary, unrelated = sources
        project.analysis.execution_mode = "exhaustive"
        project.analysis.global_reference_fragment_ids = [context.id]
        requirement = project.requirements[0]
        observed = []

        class Model:
            async def run_structured_task(self, kind, payload, *_):
                assert kind == "reference_context"
                observed.append(payload)
                selected = [f for f in payload["source_fragments"] if f["id"] == primary.id]
                return {
                    "complete": True,
                    "evidence": [
                        {
                            "document_id": f["document_id"],
                            "section_id": f["section_id"],
                            "quote": f["text"],
                        }
                        for f in selected
                    ],
                    "uncertainty": "",
                }

        runner = StructuredTaskRunner(project, Model(), ProjectStore(tmp_path))
        bundles = selected_bundles(project, sources)
        planned = reference_context_bundles(runner, requirement, bundles)
        assert len(planned) == 1
        if split_for_budget:
            merged, extra = planned[0]
            full = runner.budget.check_input(
                make_prompt(
                    "reference_context",
                    REFERENCE_CONTEXT,
                    {**merged.payload(), **extra},
                    ReferenceContextResponse,
                    runner.budget,
                )
            )
            singles = [reference_context_bundles(runner, requirement, [b])[0] for b in bundles]
            smallest_limit = max(
                runner.budget.check_input(
                    make_prompt(
                        "reference_context",
                        REFERENCE_CONTEXT,
                        {**b.payload(), **e},
                        ReferenceContextResponse,
                        runner.budget,
                    )
                )
                for b, e in singles
            )
            project.run.job_input_tokens = (full + smallest_limit) // 2
            runner = StructuredTaskRunner(project, Model(), runner.store)
        result = await collect_reference_context(requirement, project, runner, sources)
        assert len(observed) > 1 if split_for_budget else len(observed) == 1
        assert {i for data in observed for i in data["primary_fragment_ids"]} == {
            f.id for f in sources
        }
        assert {f.id for f in result} == {context.id, primary.id}
        assert unrelated.id not in {f.id for f in result}
        assert all(record.phase == "context" for record in project.analysis.coverage.values())

    asyncio.run(scenario())


@pytest.mark.parametrize("split_for_budget", [False, True])
def test_comparison_combines_themes_only_while_actual_prompt_fits(tmp_path, split_for_budget):
    from app.application.analysis.pipeline.comparison_pass import (
        compare_bundles,
        comparison_payload,
    )
    from app.application.analysis.prompts.prompt_registry import COMPARE

    async def scenario():
        project = project_fixture()
        document = project.documents[1]
        document.sections = [
            Section(id="context", label="Geltung", text="Nur bei schriftlicher Freigabe."),
            Section(id="mechanics", label="Mechanik", text="Mechanik im Grundumfang. " * 100),
            Section(id="controls", label="Steuerung", text="Steuerung im Grundumfang. " * 100),
        ]
        context, first, second = list(source_units(document).values())
        bundles = [
            SourceBundle(id=f.id, topic=f.label, role="content", primary=[f], context=[context])
            for f in (first, second)
        ]
        reference = list(source_units(project.documents[0]).values())
        request = {
            "id": "req",
            "text": "Prüfbare gemeinsame Pflicht",
            "condition_specs": [{"id": "c1"}],
        }
        observed = []

        class Model:
            async def run_structured_task(self, kind, payload, *_):
                observed.append(payload)
                return {
                    "complete": True,
                    "requirement_id": "req",
                    "condition_results": [
                        {
                            "complete": True,
                            "condition_id": "c1",
                            "status": "not_evidenced",
                            "rationale": "Kein ausreichender Nachweis im Paket.",
                            "evidence": [],
                        }
                    ],
                }

        if split_for_budget:
            budget = TaskBudget.from_run(project.run)
            merged = SourceBundle(
                id="merged",
                topic="Gemeinsame Prüfung",
                role="content",
                primary=[first, second],
                context=[context],
            )
            full = comparison_payload(request, "s", reference, merged, bundles)[1]
            complete_size = budget.check_input(
                make_prompt("comparison", COMPARE, full, ConditionPacket, budget)
            )
            single_size = max(
                budget.check_input(
                    make_prompt(
                        "comparison",
                        COMPARE,
                        comparison_payload(request, "s", reference, bundle)[1],
                        ConditionPacket,
                        budget,
                    )
                )
                for bundle in bundles
            )
            project.run.job_input_tokens = (single_size + complete_size) // 2
        runner = StructuredTaskRunner(project, Model(), ProjectStore(tmp_path))
        checked = await compare_bundles(runner, request, "s", reference, bundles)
        assert len(observed) == (2 if split_for_budget else 1)
        assert {f.id for actual, _, _ in checked for f in actual} == {first.id, second.id}
        assert all(
            any(f["text"] == context.text for f in payload["source_fragments"])
            for payload in observed
        )
        assert all(
            any(f["kind"] == "reference" for f in payload["source_fragments"])
            for payload in observed
        )
        if not split_for_budget:
            assert {b["topic"] for b in observed[0]["theme_blocks"]} == {"Mechanik", "Steuerung"}
            assert len(observed[0]["source_fragments"]) == len(reference) + 3
        assert all(
            j.input_tokens_bound <= runner.budget.input_tokens
            for j in project.analysis.jobs.values()
        )

    asyncio.run(scenario())


def test_empty_completed_sdk_answer_receives_one_correction(tmp_path):
    async def scenario():
        prompts = []

        class NativeClient:
            async def create_session(self, **options):
                class Session:
                    async def send_and_wait(self, prompt, **kwargs):
                        prompts.append(json.loads(prompt))
                        return SimpleNamespace(
                            data=SimpleNamespace(
                                content="" if len(prompts) == 1 else json.dumps(Client().response)
                            )
                        )

                    async def disconnect(self):
                        pass

                return Session()

        project = project_fixture()
        runner = StructuredTaskRunner(project, NativeClient(), ProjectStore(tmp_path))
        response, _ = await runner.run(
            "criterion_scoring", "Prüfen", {}, PointResponse, lambda value: None
        )
        assert response.scores[0].points == 10 and len(prompts) == 2
        assert prompts[1]["source_data"]["_validation_retry"]["errors"][0]["rule"] == "json_invalid"

    asyncio.run(scenario())


def test_replacing_failed_source_retires_only_obsolete_issues():
    from app.application.workflow.project_changes import invalidate
    from app.domain.processing_issues import note_issue

    project = project_fixture()
    old = next(d for d in project.documents if d.kind == "offer")
    old.active = False
    old_issue = note_issue(
        project, "document_structuring", old.id, document_id=old.id, reason="Alte Quelle"
    )
    other_issue = note_issue(
        project, "document_structuring", "other", document_id="other", reason="Andere Quelle"
    )
    invalidate(project, {project.suppliers[0].id})
    assert project.analysis.processing_issues[old_issue].status == "resolved"
    assert project.analysis.processing_issues[other_issue].status == "failed"


def test_short_meaningful_text_and_markdown_strings_have_no_arbitrary_length_rules():
    quote = {"document_id": "d", "section_id": "s", "quote": "Montage"}
    assert (
        AtomicRequirementRecord(title="Montage", text="Montage", evidence=[quote]).text == "Montage"
    )
    assert ClaimDraft(text="Ja", evidence=[quote]).text == "Ja"
    with pytest.raises(ValidationError):
        ClaimDraft(text=" \n", evidence=[quote])
    content = '{"complete":true,"scores":[{"supplier_id":"a","points":10,"rationale":"**Ja**"}]}'
    assert (
        PointResponse.model_validate_json(json_content("```json\n" + content + "\n```"))
        .scores[0]
        .rationale
        == "**Ja**"
    )
    # v0.1.11: one JSON value next to prose is read; two candidates stay ambiguous.
    explained = "Erklärung\n```json\n" + content + "\n```"
    assert PointResponse.model_validate_json(json_content(explained)).scores[0].points == 10
    with pytest.raises(ValidationError):
        PointResponse.model_validate_json(json_content(explained + "\n" + explained))


def test_output_allowance_depends_on_actual_full_prompt_not_maximum_input():
    resolved = resolve_budgets(
        {"context_tokens": 260000, "max_prompt_tokens": 250000, "max_output_tokens": 200000}
    )
    budget = TaskBudget.from_run(Run(**resolved))
    short = make_prompt("criterion_scoring", "Prüfen", {}, PointResponse, budget)
    large = make_prompt(
        "criterion_scoring", "Prüfen", {"original": "a" * 150000}, PointResponse, budget
    )
    assert json.loads(short)["max_output_tokens"] == 200000
    assert 0 < json.loads(large)["max_output_tokens"] < 200000
    assert budget.check_input(large) + json.loads(large)["max_output_tokens"] + 8192 <= 260000
    assert json.loads(large)["source_data"]["original"] == "a" * 150000


def test_four_invalid_criteria_do_not_cancel_fifth_and_resume_retries_only_failed(tmp_path):
    async def scenario():
        project, store = project_fixture(), ProjectStore(tmp_path)
        project.run.model = "chosen-other-model"
        project.run.reasoning_effort = "high"
        project.matrix.criteria = [
            project.matrix.criteria[0].model_copy(update={"id": f"c{i}", "position": f"2.{i}"})
            for i in range(5)
        ]
        calls = Counter()
        failing = True

        class Model:
            async def run_structured_task(self, kind, payload, schema, model):
                assert model == "chosen-other-model"
                key = payload["criterion"]["id"]
                calls[key] += 1
                answer = deepcopy(Client().response)
                if failing and key != "c4":
                    answer["scores"][0]["points"] = 12
                    if "_validation_retry" in payload:
                        error = payload["_validation_retry"]["errors"][0]
                        assert error["field"] == ["scores", 0, "points"]
                        assert error["constraints"]["le"] == 10
                        assert "12" in payload["_validation_retry"]["rejected_answer"]
                return answer

        model = Model()
        assert await propose_scores(project, model, store)
        assert calls == Counter({"c0": 2, "c1": 2, "c2": 2, "c3": 2, "c4": 1})
        assert len(open_issues(project)) == 4
        assert len(project.analysis.review_required) == 4
        assert all(i.attempts == 2 for i in open_issues(project))
        assert [s.points for s in project.matrix.scores if s.criterion_id == "c4"] == [10, 7]
        assert all(s.points is None for s in project.matrix.scores if s.criterion_id != "c4")
        assert project.analysis.stages["scoring"].status == "partial"
        assert all(
            j.model == "chosen-other-model" and j.reasoning_effort == "high"
            for j in project.analysis.jobs.values()
        )
        failing = False
        store = ProjectStore(tmp_path)
        project = store.get(project.id)
        assert await propose_scores(project, model, store)
        assert calls == Counter({"c0": 3, "c1": 3, "c2": 3, "c3": 3, "c4": 1})
        assert not open_issues(project)
        assert project.analysis.review_required == []
        assert project.analysis.stages["scoring"].status == "completed"
        assert all(s.points in {7, 10} for s in project.matrix.scores)
        assert await propose_scores(project, model, store)
        assert calls["c4"] == 1

    asyncio.run(scenario())


def test_12_is_corrected_once_and_never_clamped(tmp_path):
    async def scenario():
        project, store = project_fixture(), ProjectStore(tmp_path)

        class Model(Client):
            async def run_structured_task(self, kind, payload, schema, model):
                value = deepcopy(await super().run_structured_task(kind, payload, schema, model))
                value["scores"][1]["points"] = 7 if "_validation_retry" in payload else 12
                return value

        client = Model()
        assert await propose_scores(project, client, store)
        assert len(client.calls) == 2
        assert [s.points for s in project.matrix.scores] == [10, 7]
        assert not open_issues(project)
        assert sorted(j.status for j in project.analysis.jobs.values()) == ["completed", "failed"]

    asyncio.run(scenario())


def test_repair_budget_preserves_originals_and_feedback_over_rejected_answer(tmp_path):
    async def scenario():
        project = project_fixture()
        project.run.job_input_tokens = 5000
        payload = {"original": "Montage im Lieferumfang enthalten.", "source_id": "s1"}
        observed = []

        class Model:
            async def run_structured_task(self, kind, data, *args):
                observed.append(deepcopy(data))
                result = deepcopy(Client().response)
                if len(observed) == 1:
                    result["scores"][0].update(points=12, rationale="Fehler. " * 2500)
                return result

        runner = StructuredTaskRunner(project, Model(), ProjectStore(tmp_path))
        result, _ = await runner.run(
            "criterion_scoring", "Prüfen", payload, PointResponse, lambda value: None
        )
        assert result.scores[0].points == 10 and len(observed) == 2
        assert all(observed[1][k] == v for k, v in payload.items())
        correction = observed[1]["_validation_retry"]
        assert "rejected_answer" not in correction and correction["rejected_answer_omitted"]
        assert correction["errors"][0]["constraints"]["le"] == 10

    asyncio.run(scenario())


def test_scoring_receives_global_original_context_even_if_no_judgment_quotes_it():
    project = project_fixture()
    reference = project.documents[0]
    reference.sections.insert(
        0,
        Section(
            id="intro",
            label="Bedingung",
            text="Alle Werte gelten bei 20 °C; Rüsten ist ausgenommen.",
        ),
    )
    units = source_units(reference)
    ids = list(units)
    project.analysis.document_plans[reference.id] = DocumentStructurePlan(
        document_id=reference.id,
        fingerprint="plan",
        element_fingerprint=fingerprint([s.model_dump() for s in reference.sections]),
        groups=[
            DocumentGroup(topic="Betriebsbedingungen", role="global_context", primary_ids=[ids[0]]),
            DocumentGroup(topic="Takt", role="content", primary_ids=ids[1:], context_ids=[ids[0]]),
        ],
        global_context_ids=[ids[0]],
    )
    payload = _payload(project, project.matrix.criteria[0])
    assert any(f["text"] == reference.sections[0].text for f in payload["source_fragments"])


def test_model_can_resolve_an_apparent_contradiction_with_originals(tmp_path):
    async def scenario():
        project, store = project_fixture(), ProjectStore(tmp_path)
        document = project.documents[1]
        document.sections.append(
            Section(
                id="option",
                label="Option",
                text="Nur für das nicht bestellte Zusatzmodul gilt eine Taktzeit von 12 s.",
            )
        )
        sources = list(source_units(document).values())
        quotes = [
            SourceCitation(document_id=f.document_id, section_id=f.section_id, quote=f.text)
            for f in sources
        ]
        request = {
            "id": "req",
            "text": "Taktzeit höchstens 10 s.",
            "condition_specs": [{"id": "req:c1"}],
        }
        packets = [
            ConditionPacket(
                complete=True,
                requirement_id="req",
                condition_results=[
                    {
                        "complete": True,
                        "condition_id": "req:c1",
                        "status": status,
                        "rationale": "Vorläufig",
                        "evidence": [quote],
                    }
                ],
            )
            for status, quote in zip(["fulfilled", "not_fulfilled"], quotes, strict=True)
        ]
        safety = SafetyResponse(
            complete=True,
            reviewed_fragment_ids=[sources[1].id],
            concerns=[
                SafetyConcern(
                    fragment_id=sources[1].id, rationale="Mögliche Ausnahme", evidence=[quotes[1]]
                )
            ],
        )

        class Model:
            async def run_structured_task(self, kind, payload, *_):
                assert kind == "comparison_resolution"
                assert "nicht bestellte" in payload["source_fragments"][1]["text"]
                return {
                    "complete": True,
                    "requirement_id": "req",
                    "supplier_id": "a",
                    "status": "fulfilled",
                    "rationale": "Die Ausnahme gilt nur für die nicht bestellte Option.",
                    "evidence": [q.model_dump() for q in quotes],
                    "addressed_packet_ids": ["p1", "p2"],
                    "concern_resolutions": [
                        {
                            "concern_id": payload["concerns"][0]["concern_id"],
                            "resolved": True,
                            "rationale": "Nicht bestellte Option",
                            "evidence": [quotes[1].model_dump()],
                        }
                    ],
                }

        value, job = await resolve_comparison(
            StructuredTaskRunner(project, Model(), store),
            request,
            "a",
            packets,
            ["p1", "p2"],
            sources,
            safety,
        )
        assert value["status"] == "fulfilled" and job
        body = json.loads(project.analysis.jobs[job].prompt)["source_data"]
        response = ComparisonResolution.model_validate(project.analysis.jobs[job].result)
        response.concern_resolutions[0].resolved = False
        with pytest.raises(ValueError, match="Ungeklärte"):
            validate_resolution(response, body, sources)
        response.clarification = (
            "Die Ausnahme betrifft eine andere Option; ihre genaue Geltung bleibt zu klären."
        )
        validate_resolution(response, body, sources)
        response.concern_resolutions[0].resolved = True
        response.concern_resolutions[0].evidence[0].quote = "Erfunden"
        with pytest.raises(ValueError):
            validate_resolution(response, body, sources)

    asyncio.run(scenario())
