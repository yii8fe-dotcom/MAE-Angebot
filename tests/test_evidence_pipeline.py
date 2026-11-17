import asyncio
import json
from collections import Counter
from types import SimpleNamespace

import pytest

from app.evidence_models import MappingResponse, PacketAssessment
from app.evidence_pipeline import _routing_batches, aggregate_packets, run_evidence_pipeline
from app.matrix_models import (
    Criterion,
    MandatoryCriterion,
    MatrixConfiguration,
    MatrixTemplate,
    WeightScenario,
)
from app.models import Document, Evidence, Project, Requirement, Result, Section, Supplier
from app.retrieval import document_fragments, review_source_fingerprint
from app.store import ProjectStore
from app.structured_tasks import IncompleteTaskError, StructuredTaskRunner, isolated_json_call


def fixture_project(matrix=False):
    requirement = Requirement(
        id="catalog-takt",
        title="Taktzeit",
        text="Taktzeit höchstens 10 Sekunden.",
        source="fixture.csv",
    )
    reference = Document(
        id="ref",
        name="reference.txt",
        kind="reference",
        sha256="ref-one",
        size=100,
        sections=[
            Section(id="p1", label="Seite 1", text="Die Taktzeit muss höchstens 10 Sekunden sein.")
        ],
    )
    offer = Document(
        id="offer",
        name="offer.txt",
        kind="offer",
        sha256="offer-one",
        size=100,
        sections=[
            Section(
                id="p1", label="Seite 1", text="Die Taktzeit beträgt 9 Sekunden im Dauerbetrieb."
            ),
            Section(
                id="p9", label="Anhang Seite 9", text="Die zugesagte Taktzeit beträgt 12 Sekunden."
            ),
        ],
    )
    project = Project(
        name="Offlinefixture",
        is_demo=False,
        documents=[reference, offer],
        requirements=[requirement],
        catalog_requirements=[requirement],
        suppliers=[
            Supplier(id="supplier", name="Fixture", document_id="offer", document_ids=["offer"])
        ],
    )
    project.run.model = "offline-fixture"
    # Explicit small budgets keep overflow/subdivision regressions independent of product defaults.
    project.run.context_tokens = 32_000
    project.run.job_input_tokens = 16_000
    project.run.output_tokens = 4096
    project.run.budget_strategy = "utf8-bound"
    project.run.status = "running"
    if matrix:
        criteria = [
            Criterion(
                id="c-takt",
                profile_id="general",
                position="2.2",
                group_id="performance",
                title="Taktzeit",
            ),
            Criterion(
                id="c-other",
                profile_id="general",
                position="1.1",
                group_id="quality",
                title="Ergonomie",
            ),
        ]
        weights = WeightScenario(id="weights", main={"performance": 1}, sub={"c-takt": 1})
        mandatory = [MandatoryCriterion(id="ce", title="CE-Dokumentation ist zu bestätigen.")]
        template = MatrixTemplate(
            id="template",
            filename="fixture.xlsm",
            sha256="fixture",
            profiles=[],
            selected_profile_id="general",
            current_criteria=criteria,
            initial_weights=weights,
            mandatory=mandatory,
        )
        project.matrix = MatrixConfiguration(
            template=template,
            profile_id="general",
            criteria=criteria,
            scenarios=[weights],
            active_scenario_id=weights.id,
            mandatory=mandatory,
        )
    return project


class FakeModel:
    def __init__(self, project=None):
        self.calls = []
        self.project = project
        self.pause_once = False
        self.split_once = False
        self.bad_evidence = False

    async def run_structured_task(self, kind, payload, schema, model):
        self.calls.append((kind, payload, model))
        fragments = payload.get("source_fragments", [])
        if kind == "requirement_deduplication":
            return {"complete": True, "groups": []}
        if kind in {"document_structuring", "document_structure_boundary"}:
            return {
                "complete": True,
                "groups": [
                    {
                        "topic": e["section_id"],
                        "role": "content",
                        "primary_ids": [e["id"]],
                        "context_ids": [],
                    }
                    for e in payload["elements"]
                ],
                "global_context_ids": [],
            }
        if kind == "requirement_conditions":
            return {"complete": True, "segments": [payload["requirement"]["text"]]}
        if kind == "positive_safety":
            return {
                "complete": True,
                "reviewed_fragment_ids": [f["id"] for f in fragments],
                "concerns": [
                    {
                        "fragment_id": f["id"],
                        "rationale": "Late limitation.",
                        "evidence": [
                            {
                                "document_id": f["document_id"],
                                "section_id": f["section_id"],
                                "quote": f["text"],
                            }
                        ],
                    }
                    for f in fragments
                    if "12 Sekunden" in f["text"]
                ],
            }
        if kind == "mapping_batch":
            # The same judgment as a single mapping, once per supplied requirement.
            entries = []
            for requirement in payload["requirements"]:
                single = await self.run_structured_task(
                    "mapping",
                    {**payload, "requirement": requirement},
                    schema,
                    model,
                )
                entries.append(
                    {
                        "requirement_id": requirement["id"],
                        "matches": single["matches"],
                        "unmapped_reason": single["unmapped_reason"],
                    }
                )
            return {"complete": True, "requirements": entries}
        if kind == "mapping":
            candidates = [c for c in payload["criteria"] if "Takt" in c["title"]]
            return {
                "complete": True,
                "matches": [
                    {"criterion_id": c["id"], "rationale": "Fachlich passende Taktzeitanforderung."}
                    for c in candidates
                ],
                "unmapped_reason": "" if candidates else "Keine fachlich passende Definition.",
            }
        if kind == "claim_routing":
            return {
                "complete": True,
                "routes": [
                    {
                        "claim_id": c["id"],
                        "requirement_ids": [r["id"] for r in payload["requirements"]],
                        "rationale": "Alle synthetischen Anforderungen sind betroffen.",
                    }
                    for c in payload["claims"]
                ],
            }
        if kind == "comparison_resolution":
            judgments = [c for packet in payload["packets"] for c in packet["condition_results"]]
            evidence = list(
                {
                    json.dumps(e, sort_keys=True): e for c in judgments for e in c["evidence"]
                }.values()
            )
            adverse = any(c["status"] == "not_fulfilled" for c in judgments)
            positive = any(c["status"] == "fulfilled" for c in judgments)
            status = "contradictory" if adverse and positive else judgments[0]["status"]
            if payload["concerns"] and status == "fulfilled":
                status = "partial"
            return {
                "complete": True,
                "requirement_id": payload["requirement"]["id"],
                "supplier_id": payload["supplier_id"],
                "status": status,
                "rationale": "Synthetisches Gesamturteil anhand der beiden ursprünglichen Taktangaben.",
                "evidence": evidence,
                "clarification": "Die Geltung bleibt offen."
                if status in {"partial", "contradictory"}
                else "",
                "addressed_packet_ids": [p["packet_id"] for p in payload["packets"]],
                "concern_resolutions": [
                    {
                        "concern_id": c["concern_id"],
                        "resolved": False,
                        "rationale": "Die Testantwort lässt die Geltung bewusst offen.",
                        "evidence": c["evidence"],
                    }
                    for c in payload["concerns"]
                ],
            }
        fragment = next(
            (f for f in reversed(fragments) if f["id"] in payload.get("primary_fragment_ids", [])),
            fragments[-1],
        )
        quote = {
            "document_id": fragment["document_id"],
            "section_id": fragment["section_id"],
            "quote": fragment["text"],
        }
        if kind == "reference":
            if self.split_once and len(fragment["text"]) > 256:
                self.split_once = False
                return {"complete": False, "requirements": []}
            return {
                "complete": True,
                "requirements": [
                    {
                        "title": "Taktzeit",
                        "text": "Taktzeit höchstens 10 Sekunden.",
                        "priority": "Muss",
                        "evidence": [quote],
                    }
                ],
            }
        if kind == "reference_context":
            return {"complete": True, "evidence": [quote]}
        if kind == "claim_extraction":
            return {"complete": True, "claims": [{"text": fragment["text"], "evidence": [quote]}]}
        assert kind == "comparison"
        if self.pause_once:
            self.pause_once = False
            self.project.run.pause_requested = True
        # The fixture can receive both original offer statements in one packet.
        # Preserve the same contradictory judgment and both supporting quotes.
        offered = [f for f in fragments if f["kind"] == "offer"]
        quotes = [
            {"document_id": f["document_id"], "section_id": f["section_id"], "quote": f["text"]}
            for f in offered
        ]
        if self.bad_evidence:
            quotes[0]["document_id"] = "another_supplier"
        adverse = any("12 Sekunden" in f["text"] for f in offered)
        positive = any("12 Sekunden" not in f["text"] for f in offered)
        packet = {
            "complete": True,
            "status": "contradictory"
            if adverse and positive
            else "not_fulfilled"
            if adverse
            else "fulfilled",
            "rationale": "Die ausdrücklich angebotene Taktzeit ist belegt.",
            "evidence": quotes,
        }
        return {
            "complete": True,
            "requirement_id": payload["requirement"]["id"],
            "condition_results": [
                {**packet, "condition_id": c["id"]}
                for c in payload["requirement"]["condition_specs"]
            ],
        }


def test_exhaustive_late_contradiction_is_persistent_and_cached(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        model = FakeModel()
        assert await run_evidence_pipeline(project, model, store)
        assert project.results[0].status == "contradictory"
        assert len(project.results[0].evidence) == 2
        assert project.requirements[0].id == "catalog-takt"
        assert {
            v.section_id for v in project.analysis.coverage.values() if v.phase == "comparison"
        } == {"p1", "p9"}
        assert project.analysis.reference_complete and project.analysis.offers_complete
        assert all(j.prompt and j.model for j in project.analysis.jobs.values())
        calls = len(model.calls)
        recovered_store = ProjectStore(tmp_path)
        recovered = recovered_store.get(project.id)
        recovered.run.status = "running"
        assert await run_evidence_pipeline(recovered, model, recovered_store)
        assert len(model.calls) == calls
        assert len(recovered.results) == 1

    asyncio.run(scenario())


def test_partial_reference_and_offer_are_processed_with_explicit_warnings(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        for document in project.documents:
            document.read_complete = False
        model = FakeModel()
        assert await run_evidence_pipeline(project, model, store)
        assert set(project.analysis.document_plans) == {"ref", "offer"}
        assert project.results[0].status == "contradictory"
        assert "unvollständig" in project.results[0].clarification
        assert len(project.results[0].evidence) == 2
        assert all(
            issue.status == "warning"
            for issue in project.analysis.processing_issues.values()
            if issue.status != "resolved"
        )
        structure_inputs = [
            payload for kind, payload, _ in model.calls if kind == "document_structuring"
        ]
        assert all(payload["document_reading_warning"] for payload in structure_inputs)
        comparison_input = next(payload for kind, payload, _ in model.calls if kind == "comparison")
        assert comparison_input["requirement"]["source_completeness_warning"]
        assert not project.analysis.reference_complete

    asyncio.run(scenario())


def test_matrix_mapping_mandatory_and_weight_changes_need_no_model_calls(tmp_path):
    async def scenario():
        project, store = fixture_project(matrix=True), ProjectStore(tmp_path)
        model = FakeModel()
        assert await run_evidence_pipeline(project, model, store)
        extracted = next(r for r in project.requirements if r.id.startswith("ref-"))
        assert extracted.criterion_ids == ["c-takt"] and extracted.evidence
        assert any(r.id == "mandatory:ce" and r.priority == "Muss" for r in project.requirements)
        assert project.matrix.criteria[0].requirement_ids == [extracted.id]
        calls = len(model.calls)
        project.matrix.scenarios[0].main["performance"] = 0.3
        assert await run_evidence_pipeline(project, model, store)
        assert len(model.calls) == calls
        assert not any(
            "scenarios" in json.dumps(p) or "weight" in json.dumps(p) for _, p, _ in model.calls
        )

    asyncio.run(scenario())


def test_pause_resumes_completed_packet_without_duplicating_or_skipping(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        model = FakeModel(project)
        model.pause_once = True
        assert not await run_evidence_pipeline(project, model, store)
        assert project.run.status == "paused" and not project.results
        project.run.pause_requested = False
        project.run.status = "running"
        assert await run_evidence_pipeline(project, model, store)
        assert Counter(kind for kind, _, _ in model.calls)["comparison"] == 1
        assert project.results[0].status == "contradictory"

    asyncio.run(scenario())


def test_foreign_quote_is_rejected_before_result_or_coverage(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        model = FakeModel()
        model.bad_evidence = True
        assert await run_evidence_pipeline(project, model, store)
        failed = [i for i in project.analysis.processing_issues.values() if i.status == "failed"]
        assert len(failed) == 1 and failed[0].supplier_id == "supplier"
        assert failed[0].attempts == 2
        assert project.analysis.stages["comparison"].status == "partial"
        assert not project.results
        assert not any(c.phase == "comparison" for c in project.analysis.coverage.values())
        assert any(j.status == "failed" for j in project.analysis.jobs.values())

    asyncio.run(scenario())


def test_inactive_revision_is_not_read_and_changed_offer_invalidates_only_dependencies(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        old = project.documents[1].model_copy(
            deep=True, update={"id": "old", "active": False, "read_complete": False}
        )
        project.documents.append(old)
        project.suppliers[0].document_ids.append("old")
        model = FakeModel()
        await run_evidence_pipeline(project, model, store)
        before = Counter(kind for kind, _, _ in model.calls)
        project.documents[1].sections[1].text = "Die zugesagte Taktzeit beträgt 9 Sekunden."
        project.documents[1].sha256 = "offer-two"
        await run_evidence_pipeline(project, model, store)
        after = Counter(kind for kind, _, _ in model.calls)
        assert after["reference"] == before["reference"]
        assert after["comparison"] > before["comparison"]
        assert project.results[0].status == "fulfilled"
        assert not any('"old"' in json.dumps(p) for _, p, _ in model.calls)

    asyncio.run(scenario())


def test_explicit_incomplete_reference_is_corrected_without_speculative_splitting(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        project.documents[0].sections[0].text *= 12
        model = FakeModel()
        model.split_once = True
        assert await run_evidence_pipeline(project, model, store)
        assert any(
            j.kind == "reference" and j.status == "failed" for j in project.analysis.jobs.values()
        )
        assert project.analysis.reference_complete
        assert (
            len(
                [
                    j
                    for j in project.analysis.jobs.values()
                    if j.kind == "reference" and j.status == "completed"
                ]
            )
            == 1
        )
        reference_payloads = [p for kind, p, _ in model.calls if kind == "reference"]
        assert len(reference_payloads) == 2
        assert (
            reference_payloads[0]["source_fragments"] == reference_payloads[1]["source_fragments"]
        )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "setting,value", [("reasoning_effort", "high"), ("context_tier", "long_context")]
)
def test_model_option_change_cannot_reuse_completed_jobs(tmp_path, setting, value):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        model = FakeModel()
        assert await run_evidence_pipeline(project, model, store)
        before = Counter(kind for kind, _, _ in model.calls)
        prior_jobs = set(project.analysis.jobs)
        setattr(project.run, setting, value)
        assert await run_evidence_pipeline(project, model, store)
        after = Counter(kind for kind, _, _ in model.calls)
        assert after["reference"] > before["reference"]
        assert after["comparison"] > before["comparison"]
        new_jobs = set(project.analysis.jobs) - prior_jobs
        assert new_jobs
        assert all(getattr(project.analysis.jobs[key], setting) == value for key in new_jobs)

    asyncio.run(scenario())


def test_budget_failure_and_stale_reply_never_publish_results(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        model = FakeModel()
        runner = StructuredTaskRunner(project, model, store)
        with pytest.raises(ValueError, match="Eingabebudget"):
            await runner.run("mapping", "Prüfung", {"huge": "x" * 20000}, MappingResponse)
        assert not model.calls

        class StaleModel:
            async def run_structured_task(self, *_):
                project.revision += 1
                return {"complete": True, "criterion_ids": [], "rationale": "Keine Zuordnung."}

        runner = StructuredTaskRunner(project, StaleModel(), store)
        with pytest.raises(ValueError, match="überholter"):
            await runner.run("mapping", "Prüfung", {}, MappingResponse)
        assert not any(j.status == "completed" for j in project.analysis.jobs.values())

    asyncio.run(scenario())


def test_output_overflow_is_not_truncated_and_sessions_are_isolated(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)

        class LargeModel:
            async def run_structured_task(self, *_):
                return {"complete": True, "criterion_ids": [], "rationale": "x" * 5000}

        with pytest.raises(IncompleteTaskError, match="Ausgabebudget"):
            await StructuredTaskRunner(project, LargeModel(), store).run(
                "mapping", "Test", {}, MappingResponse
            )
        assert all(j.result is None for j in project.analysis.jobs.values())

        class Session:
            disconnected = False

            async def send_and_wait(self, *_args, **_kwargs):
                return SimpleNamespace(data=SimpleNamespace(content='{"complete":true}'))

            async def disconnect(self):
                self.disconnected = True

        class SDK:
            async def create_session(self, **kwargs):
                self.config = kwargs
                self.session = Session()
                return self.session

        sdk = SDK()
        assert (
            await isolated_json_call(sdk, "fixture", "mapping", {}, "prompt", {})
            == '{"complete":true}'
        )
        assert sdk.config["available_tools"] == [] and sdk.config["mcp_servers"] == {}
        assert sdk.config["infinite_sessions"] == {"enabled": False}
        assert sdk.config["enable_config_discovery"] is False and sdk.session.disconnected

    asyncio.run(scenario())


def test_unknown_packets_do_not_turn_missing_evidence_into_failure():
    result = aggregate_packets(
        [
            PacketAssessment(
                complete=True,
                status="not_evidenced",
                rationale="In diesem Fragment steht keine Aussage zur Anforderung.",
                evidence=[],
            )
        ]
    )
    assert result["status"] == "not_evidenced" and result["evidence"] == []


class RoutingModel(FakeModel):
    def __init__(self, first_status="fulfilled"):
        super().__init__()
        self.first_status = first_status

    async def run_structured_task(self, kind, payload, schema, model):
        value = await super().run_structured_task(kind, payload, schema, model)
        if kind == "reference":
            value["context_scope"] = "local"
        if kind == "claim_extraction":
            fragment = payload["source_fragments"][0]
            claim = value["claims"][0]
            if fragment["section_id"] == "p1":
                claim["scope"] = "local"
            else:
                claim["scope"] = "global" if "Global" in fragment["text"] else "local"
        if kind == "claim_routing":
            for route in value["routes"]:
                claim = next(c for c in payload["claims"] if c["id"] == route["claim_id"])
                if "Dauerbetrieb" not in claim["text"]:
                    route["requirement_ids"] = []
        if kind == "comparison" and payload["source_fragments"][-1]["section_id"] == "p1":
            for condition in value["condition_results"]:
                condition["status"] = self.first_status
        return value


def test_targeted_mode_indexes_every_fragment_but_avoids_irrelevant_comparisons(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        project.requirements[0].priority = "Soll"
        project.documents[1].sections[
            1
        ].text = "Die allgemeine Lieferantenadresse lautet Musterstraße 1."
        model = RoutingModel()
        assert await run_evidence_pipeline(project, model, store)
        counts = Counter(kind for kind, _, _ in model.calls)
        assert counts["claim_extraction"] == 2 and counts["comparison"] == 1
        assert counts["reference_context"] == 0
        assert counts["positive_safety"] == 1
        assert project.results[0].status == "fulfilled"
        assert "Nicht jedes Fragment" in project.results[0].rationale
        assert len([c for c in project.analysis.coverage.values() if c.phase == "offer"]) == 2
        assert len([c for c in project.analysis.coverage.values() if c.phase == "comparison"]) == 1
        assert project.analysis.planned_comparison_packets == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("status", ["not_evidenced", "not_fulfilled", "partial"])
def test_targeted_adverse_or_uncertain_result_scans_full_original_bundle(tmp_path, status):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        project.requirements[0].priority = "Soll"
        model = RoutingModel(status)
        assert await run_evidence_pipeline(project, model, store)
        assert Counter(kind for kind, _, _ in model.calls)["comparison"] == 2
        assert {
            c.section_id for c in project.analysis.coverage.values() if c.phase == "comparison"
        } == {"p1", "p9"}

    asyncio.run(scenario())


def test_targeted_global_exception_is_compared_even_after_positive_candidate(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        project.documents[1].sections[
            1
        ].text = "Global verbindlich ist eine Taktzeit von 12 Sekunden."
        model = RoutingModel()
        assert await run_evidence_pipeline(project, model, store)
        assert project.results[0].status == "contradictory"
        assert Counter(kind for kind, _, _ in model.calls)["comparison"] == 1

    asyncio.run(scenario())


def test_routing_batches_cover_every_requirement_within_budget(tmp_path):
    project = fixture_project()
    requirements = [
        Requirement(
            id=f"r{i}",
            title=f"Bedingung {i}",
            text=("Prüfbare Bedingung ohne Kürzung. " * 12),
            source="synthetische Testanforderung",
        )
        for i in range(80)
    ]
    runner = StructuredTaskRunner(project, FakeModel(), ProjectStore(tmp_path))
    fragment = document_fragments(project.documents[1], 1024)[0]
    batches = _routing_batches(runner, requirements, fragment)
    assert len(batches) > 1
    assert [r["id"] for batch in batches for r in batch] == [r.id for r in requirements]


def test_human_review_survives_resume_and_weight_change_with_same_sources(tmp_path):
    async def scenario():
        project, store = fixture_project(matrix=True), ProjectStore(tmp_path)
        model = FakeModel()
        assert await run_evidence_pipeline(project, model, store)
        calls = len(model.calls)
        reviewed = project.model_copy(deep=True)
        reviewed.revision += 1
        reviewed.results[0].status = "fulfilled"
        reviewed.results[0].reviewer = "Fachliche Prüferin"
        reviewed.results[0].reviewed_at = "2026-09-12T12:00:00Z"
        reviewed.results[0].rationale = "Die Geltung der Angebotsaussagen wurde fachlich geklärt."
        reviewed.matrix.scenarios[0].main["performance"] = 0.4
        expected = reviewed.results[0].model_dump()
        store.save(reviewed)
        assert await run_evidence_pipeline(reviewed, model, store)
        assert len(model.calls) == calls
        assert reviewed.results[0].model_dump() == expected

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["response", "failure", "transient"])
def test_replaced_project_is_never_overwritten_by_late_job_or_error_checkpoint(tmp_path, outcome):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)

        class ReplacedModel:
            calls = 0

            async def run_structured_task(self, *_):
                self.calls += 1
                replacement = project.model_copy(deep=True)
                replacement.revision += 1
                replacement.name = "Neuere fachliche Prüfung"
                replacement.run.status = "paused"
                store.save(replacement)
                if outcome == "failure":
                    raise ValueError("synthetischer Modellfehler")
                if outcome == "transient":
                    raise ConnectionError("synthetischer Verbindungsfehler")
                return {"complete": True, "criterion_ids": [], "rationale": "Keine Zuordnung."}

        model = ReplacedModel()
        with pytest.raises(ValueError):
            await StructuredTaskRunner(project, model, store).run(
                "mapping", "Prüfung", {}, MappingResponse
            )
        assert model.calls == 1
        assert store.get(project.id).name == "Neuere fachliche Prüfung"
        assert store.get(project.id).revision == project.revision + 1
        recovered = ProjectStore(tmp_path).get(project.id)
        assert recovered.name == "Neuere fachliche Prüfung"

    asyncio.run(scenario())


def test_supplier_packets_and_cached_jobs_never_cross_supplier_scope(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        second = project.documents[1].model_copy(
            deep=True, update={"id": "second-offer", "sha256": "second-sha"}
        )
        second.sections = [
            Section(
                id="p1", label="Seite 1", text="Die zweite Maschine bietet ausdrücklich 8 Sekunden."
            )
        ]
        project.documents.append(second)
        project.suppliers.append(
            Supplier(id="second", name="Zweiter Anbieter", document_id=second.id)
        )
        model = FakeModel()
        assert await run_evidence_pipeline(project, model, store)
        for kind, payload, _ in model.calls:
            if kind != "comparison":
                continue
            expected = "second-offer" if payload["supplier_id"] == "second" else "offer"
            assert {
                f["document_id"] for f in payload["source_fragments"] if f["kind"] == "offer"
            } == {expected}
        judgments = {r.supplier_id: r for r in project.results}
        assert judgments["supplier"].status == "contradictory"
        assert judgments["second"].status == "fulfilled"
        assert {e.document_id for e in judgments["second"].evidence} == {"second-offer"}

    asyncio.run(scenario())


def test_review_before_first_model_result_is_bound_to_sources_and_preserved(tmp_path):
    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        requirement, supplier = project.requirements[0], project.suppliers[0]
        manual = Result(
            requirement_id=requirement.id,
            supplier_id=supplier.id,
            status="fulfilled",
            rationale="Die Angebotsgeltung wurde anhand der Originalunterlagen fachlich bestätigt.",
            evidence=[
                Evidence(
                    document_id="offer",
                    section_id="p1",
                    quote=project.documents[1].sections[0].text,
                )
            ],
            mode="copilot",
            model="human-review",
            reviewer="Fachliche Prüfung",
            reviewed_at="2026-09-12T12:00:00Z",
            review_source_fingerprint=review_source_fingerprint(
                project, requirement.id, supplier.id
            ),
        )
        project.results = [manual]
        model = FakeModel()
        assert await run_evidence_pipeline(project, model, store)
        assert project.results[0] is manual
        assert Counter(kind for kind, _, _ in model.calls)["comparison"] == 0
        project.documents[1].sha256 = "changed-original-offer"
        project.documents[1].revision += 1
        assert await run_evidence_pipeline(project, model, store)
        assert project.results[0].status == "contradictory"
        assert project.results[0].reviewer == ""
        assert Counter(kind for kind, _, _ in model.calls)["comparison"] == 1

    asyncio.run(scenario())


def test_review_source_binding_ignores_weights_models_and_document_order():
    project = fixture_project(matrix=True)
    args = (project.requirements[0].id, project.suppliers[0].id)
    original = review_source_fingerprint(project, *args)
    project.run.model = "a-different-model"
    project.run.reader_model = "a-different-reader"
    project.matrix.scenarios[0].main["performance"] = 0.1
    project.documents.reverse()
    assert review_source_fingerprint(project, *args) == original
    project.requirements[0].conditions = "Gilt einschließlich Beladung."
    assert review_source_fingerprint(project, *args) != original
