import asyncio
import io
import json

import pypdfium2 as pdfium
import pytest

from app.adapters.outbound.documents.documents import read_document
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.catalogue_comparison import requirement_payload
from app.application.analysis.pipeline.criterion_evidence import ensure_criterion_evidence
from app.application.analysis.pipeline.offer_parts import PartBudget, offer_projection, plan_offer
from app.application.analysis.tasks.comparison_sessions import (
    OfferBudgetExceeded,
    SupplierConversation,
)
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.application.evaluation.scoring import _payload, propose_scores
from app.domain.models import Section
from app.domain.processing_issues import open_issues
from app.infrastructure.budgeting import BudgetExceededError
from app.infrastructure.work_pool import PauseRequested
from tests.application.analysis.pipeline.test_catalogue_comparison import (
    FakeClient,
    execute,
    project_fixture,
)
from tests.application.analysis.pipeline.test_criterion_evidence import project_with_criteria


@pytest.mark.parametrize("count", [500, 501])
def test_pdf_page_limit(count, tmp_path):
    data = io.BytesIO()
    with pdfium.PdfDocument.new() as pdf:
        for _ in range(count):
            pdf.new_page(100, 100).close()
        pdf.save(data)
    if count == 500:
        assert (
            read_document("Plan.pdf", data.getvalue(), "offer", root=tmp_path).page_count == count
        )
    else:
        with pytest.raises(ValueError, match="500 Seiten"):
            read_document("Plan.pdf", data.getvalue(), "offer", root=tmp_path)


def test_file_and_text_limits():
    size = 50 * 1024 * 1024
    content = b"A" * 5_000_000
    assert read_document("A.txt", content.ljust(size), "offer").size == size
    with pytest.raises(ValueError, match="50 MB"):
        read_document("A.txt", bytes(size + 1), "offer")
    with pytest.raises(ValueError, match="5 Millionen"):
        read_document("A.md", content + b"A", "offer")


def test_multipart_budget(client):
    for length, status in [(500 * 1024**2 + 1024, 200), (502 * 1024**2, 413)]:
        assert (
            client.get("/api/health", headers={"Content-Length": str(length)}).status_code == status
        )


def test_split_requires_single_fresh_task_that_fits_without_offer(tmp_path):
    project = project_fixture(2)
    project.run.job_input_tokens = 10_000
    runner = StructuredTaskRunner(project, FakeClient(), ProjectStore(tmp_path))
    items = [requirement_payload(r) for r in project.requirements]
    doc = project.documents[-1]
    doc.sections[0].text = "x" * 90_000
    session = SupplierConversation(runner, "supplier-0", offer_projection([doc]), "")
    with pytest.raises(BudgetExceededError) as batch:
        session._prompt(items, False, (), True)
    assert not isinstance(batch.value, OfferBudgetExceeded)
    with pytest.raises(OfferBudgetExceeded):
        session._prompt(items[:1], False, (), True)
    items[0]["text"] = "x" * 90_000
    with pytest.raises(BudgetExceededError) as single:
        session._prompt(items[:1], False, (), True)
    assert not isinstance(single.value, OfferBudgetExceeded)


class PartClient(FakeClient):
    def __init__(self, behavior=None, plan=None):
        super().__init__(behavior, telemetry=False)
        self.structured = []
        self.plan = plan

    async def run_structured_task(self, kind, payload, schema, model):
        self.structured.append((kind, payload))
        if kind in {"document_structuring", "document_structure_boundary"}:
            return {
                "complete": True,
                "groups": [
                    {"topic": "Montage", "role": "content", "primary_ids": payload["primary_ids"]}
                ],
            }
        if kind == "offer_part_plan":
            ids = [b["id"] for b in payload["blocks"]]
            return (
                self.plan(payload)
                if self.plan
                else {"complete": True, "parts": [{"block_ids": [i]} for i in ids]}
            )
        if kind == "comparison_part_resolution":
            return {
                "complete": True,
                "results": [
                    {
                        "complete": True,
                        "supplier_id": item["supplier_id"],
                        "requirement_id": item["requirement"]["id"],
                        "status": "partial",
                        "rationale": "Montage im Hauptangebot. Variante B ist ausgenommen.",
                        "addressed_packet_ids": [p["packet_id"] for p in item["packets"]],
                        "evidence": [e for p in item["packets"] for e in p["evidence"]],
                    }
                    for item in payload["requirements"]
                ],
            }
        if kind == "criterion_scoring":
            return {
                "complete": True,
                "scores": [
                    {"supplier_id": s["supplier_id"], "points": 10, "rationale": "Gesamtbefund."}
                    for s in payload["suppliers"]
                ],
            }
        raise AssertionError(kind)


def large_project(count=2, suppliers=1):
    project = project_fixture(count, suppliers)
    project.run.job_input_tokens = 11_000
    main = project.documents[1]
    main.sections[0].text = "Yes. Montage ist enthalten."
    main.sections.append(Section(id="bulk", label="Details", text="A" * 15_000))
    appendix = main.model_copy(deep=True, update={"id": "appendix", "name": "Anhang.md"})
    appendix.sections = [
        Section(id="s1", label="Variante B", text="Ausnahme: Variante B ohne Montage."),
        Section(id="bulk", label="Details", text="B" * 15_000),
    ]
    project.documents.append(appendix)
    project.suppliers[0].document_ids = [main.id, appendix.id]
    return project


def test_plan_uses_metadata_checks_real_part_budgets_and_keeps_structure(tmp_path):
    project = large_project()
    supplier = project.suppliers[0]
    docs = project.documents[1:]
    store = ProjectStore(tmp_path)

    def too_large(payload):
        ids = [b["id"] for b in payload["blocks"]]
        return {
            "complete": True,
            "parts": [{"block_ids": [i]} for i in ids],
            "package_context_ids": ids,
        }

    client = PartClient(plan=too_large)
    runner = StructuredTaskRunner(project, client, store)

    def probe(session):
        return session._prompt([requirement_payload(project.requirements[0])], False, (), True)

    async def plan():
        budget = PartBudget(runner, supplier)
        budget.add(probe)
        return await plan_offer(runner, supplier, docs, offer_projection(docs), budget)

    with pytest.raises(ValueError):
        asyncio.run(plan())
    plans = [d for k, d in client.structured if k == "offer_part_plan"]
    assert len(plans) == 2 and "Pflichtkontext" in str(plans[-1])
    assert "AAAA" not in json.dumps(plans) and "BBBB" not in json.dumps(plans)
    assert set(ProjectStore(tmp_path).get(project.id).analysis.document_plans) == {
        d.id for d in docs
    }


def test_rejected_plan_keeps_other_supplier_and_retries_only_planning(tmp_path):
    project, store = large_project(suppliers=2), ProjectStore(tmp_path)

    def invalid(payload):
        return {"complete": True, "parts": [{"block_ids": ["b1", "b1"]}]}

    client = PartClient(plan=invalid)
    execute(project, client, store)
    assert [r.supplier_id for r in project.results] == ["supplier-1"] * 2
    assert all("Mehrfach" in i.reason for i in open_issues(project))
    assert [k for k, _ in client.structured].count("offer_part_plan") == 2
    client.structured.clear()
    client.calls.clear()
    project.run.id = "resume"
    execute(project, client, store)
    assert [k for k, _ in client.structured] == ["offer_part_plan"] and not client.calls


def test_part_citations_and_targeted_retry(tmp_path):
    project = large_project()

    async def neighbor(session, request, response):
        if session.documents[0]["document_id"] == "appendix":
            response["results"][0]["evidence"][0]["quote"] = "Yes."
        return response

    client = PartClient(neighbor)
    execute(project, client, ProjectStore(tmp_path))
    partition = project.analysis.offer_partitions["supplier-0"]
    assert set(partition.rows["Teil 1 von 2"]) == {"r000", "r001"}
    assert set(partition.rows["Teil 2 von 2"]) == {"r001"}
    assert all(r.requirement_id != "r000" for r in project.results)
    correction = [d for _, d in client.calls if d["task"] == "comparison_part_correction"]
    assert [r["id"] for r in correction[0]["source_data"]["requirements"]] == ["r000"]


def test_oversized_offer_gets_one_ai_judgment_per_requirement_with_both_originals(tmp_path):
    project = large_project(4)

    async def commitment(session, request, response):
        if session.documents[0]["document_id"] == "offer-0":
            for row in response["results"]:
                row["evidence"][0]["quote"] = "Montage ist enthalten."
        return response

    client = PartClient(commitment)
    execute(project, client, ProjectStore(tmp_path))
    assert not open_issues(project) and len(project.results) == 4
    resolutions = [p for k, p in client.structured if k == "comparison_part_resolution"]
    assert len(resolutions) == 1 and len(resolutions[0]["requirements"]) == 4
    assert len(resolutions[0]["source_fragments"]) == 2
    for result in project.results:
        assert result.status == "partial" and "Variante B" in result.rationale
        assert result.prompt_version.startswith("comparison_part_resolution:")
        assert {c.quote for c in result.evidence} == {
            "Montage ist enthalten.",
            "Ausnahme: Variante B ohne Montage.",
        }


@pytest.mark.parametrize("sheet_only", [False, True])
def test_scoring_reads_part_sheets_and_reuses_them(tmp_path, sheet_only):
    project = large_project()
    project.matrix = project_with_criteria().matrix
    if sheet_only:
        project.requirements = []
        project.matrix.criteria = project.matrix.criteria[2:4]
    store = ProjectStore(tmp_path)
    store.save(project)

    async def facts(session, request, response):
        if request["task"] != "criterion_part_evidence":
            return response
        doc = session.documents[0]
        text = doc["sections"][0]["text"]
        return {
            "entries": [
                {
                    "criterion_id": c["id"],
                    "fact": text if c["id"] == "service" else "Keine Aussage in diesem Teil",
                    "evidence": [
                        {"document_id": doc["document_id"], "section_id": "s1", "quote": text}
                    ]
                    if c["id"] == "service"
                    else [],
                }
                for c in request["source_data"]["criteria"]
            ]
        }

    client = PartClient(facts)
    if not sheet_only:
        execute(project, client, store)
    asyncio.run(ensure_criterion_evidence(project, StructuredTaskRunner(project, client, store)))
    assert set(project.analysis.criterion_part_evidence["supplier-0"]) == {
        "Teil 1 von 2",
        "Teil 2 von 2",
    }
    assert sum(req["task"] == "criterion_part_evidence" for _, req in client.calls) == 2
    service, experience = [c for c in project.matrix.criteria if c.id in {"service", "experience"}]
    facts = _payload(project, service)["suppliers"][0]["criterion_evidence"]
    assert {f["evidence"][0]["document_id"] for f in facts} == {"offer-0", "appendix"}
    assert _payload(project, experience)["suppliers"][0]["criterion_evidence"] == [
        {"fact": "Keine Aussage im Angebot", "evidence": []}
    ]
    client = PartClient()
    fresh_store = ProjectStore(tmp_path)
    saved = fresh_store.get(project.id)
    asyncio.run(ensure_criterion_evidence(saved, StructuredTaskRunner(saved, client, fresh_store)))
    assert not client.calls and not client.structured
    assert asyncio.run(propose_scores(saved, client, fresh_store))
    scoring = [
        data
        for kind, data in client.structured
        if kind == "criterion_scoring" and data["criterion"]["id"] == "service"
    ]
    assert len(scoring) == 1 and len(scoring[0]["suppliers"][0]["criterion_evidence"]) == 2
    assert next(s.points for s in saved.matrix.scores if s.criterion_id == "service") == 10


def test_pause_then_resume_reuses_every_saved_pair_and_unchanged_supplier(tmp_path):
    project, store = large_project(1, 2), ProjectStore(tmp_path)

    async def pause_after_first_part(session, request, response):
        if request["task"] == "comparison_part":
            project.run.pause_requested = True
        return response

    paused = PartClient(pause_after_first_part)
    with pytest.raises(PauseRequested):
        execute(project, paused, store)
    store = ProjectStore(tmp_path)
    project = store.get(project.id)
    partition = project.analysis.offer_partitions["supplier-0"]
    assert sum(len(rows) for rows in partition.rows.values()) == 1
    assert [r.supplier_id for r in project.results] == ["supplier-1"]
    project.run.pause_requested = False
    project.run.id = "resumed"
    client = PartClient()
    execute(project, client, store)
    assert [(s.documents[0]["document_id"], r["task"]) for s, r in client.calls] == [
        ("appendix", "comparison_part")
    ]
    assert [k for k, _ in client.structured] == ["comparison_part_resolution"]
    assert len(project.results) == 2 and not open_issues(project)
    fresh = PartClient()
    execute(project, fresh, store)
    assert not fresh.calls and not fresh.structured
    appendix = next(d for d in project.documents if d.id == "appendix")
    appendix.revision += 1
    appendix.sections[0].text += " Lieferumfang aktualisiert."
    changed = PartClient()
    execute(project, changed, store)
    assert changed.calls and all(
        s.documents[0]["document_id"] != "offer-1" for s, _ in changed.calls
    )
    assert any("aktualisiert" in e.quote for r in project.results for e in r.evidence)


def test_changed_requirement_only_repeats_its_part_rows_and_final(tmp_path):
    project, store = large_project(4), ProjectStore(tmp_path)
    execute(project, PartClient(), store)
    project.requirements[1].text += " Vertrag prüfen."
    client = PartClient()
    execute(project, client, store)
    for _, req in client.calls:
        assert [r["id"] for r in req["source_data"]["requirements"]] == ["r001"]
    final = [p for k, p in client.structured if k == "comparison_part_resolution"]
    assert len(final) == 1 and [i["requirement"]["id"] for i in final[0]["requirements"]] == [
        "r001"
    ]
    assert len(project.results) == 4


def test_missing_part_receipt_invalidates_final_even_if_previous_resolution_exists(tmp_path):
    project, store = large_project(1), ProjectStore(tmp_path)
    execute(project, PartClient(), store)
    partition = project.analysis.offer_partitions["supplier-0"]
    del partition.rows["Teil 2 von 2"]["r000"]

    async def invalid(session, request, response):
        return {"results": []}

    client = PartClient(invalid)
    execute(project, client, store)
    assert not project.results and open_issues(project, "comparison")
    assert not any(k == "comparison_part_resolution" for k, _ in client.structured)


def test_table_subdivision_uses_model_boundaries_and_rejects_same_section_neighbor(tmp_path):
    project = project_fixture(count=1)
    project.run.job_input_tokens = 12_000
    project.requirements[0].text += " Vollständiger Solltext." * 400
    header = "| Variante | Inhalt |\n|---|---|\n"
    variant_b = "| Variante B | Ausnahme |"
    original = (
        header + "| Standard | Zusage |\n" * 460 + variant_b + "\n" + "| B | Option |\n" * 680
    )
    project.documents[1].sections[0].text = original

    class TableClient(PartClient):
        async def run_structured_task(self, kind, payload, schema, model):
            if kind == "offer_element_subdivision":
                self.structured.append((kind, payload))
                assert original in payload["source"]["text"]
                return {"complete": True, "cuts": [{"opening": variant_b, "topic": "Variante B"}]}
            return await super().run_structured_task(kind, payload, schema, model)

    def model_plan(payload):
        element = payload["blocks"][0]["elements"][0]
        cut = element["subdivisions"][0]["start"]
        return {
            "complete": True,
            "parts": [
                {"intervals": [{"element_id": element["id"], "start": start, "end": end}]}
                for start, end in [(0, cut), (cut, len(original))]
            ],
        }

    async def cite_neighbor(session, request, response):
        response["results"][0]["evidence"][0]["quote"] = variant_b
        return response

    client = TableClient(cite_neighbor, plan=model_plan)
    execute(project, client, ProjectStore(tmp_path))
    first = [
        r["source_data"]["offer_documents"][0]["sections"][0]
        for _, r in client.calls
        if r["task"] == "comparison_part" and "offer_documents" in r["source_data"]
    ]
    assert "".join(s["text"] for s in first) == original
    assert first[0]["end"] == first[1]["start"] == original.index(variant_b)
    assert first[1]["table_context"][0]["text"] == header
    assert not project.results and len(open_issues(project, "comparison")) == 1
    assert [r["task"] for _, r in client.calls].count("comparison_part_correction") == 1


def test_fitting_offer_keeps_the_single_session_calls_without_parts(tmp_path):
    project, client = project_fixture(count=12), FakeClient(telemetry=False)
    execute(project, client, ProjectStore(tmp_path))
    requests = [request for _, request in client.calls]
    assert [r["task"] for r in requests] == ["comparison_batch", "comparison_batch"]
    assert len(client.sessions) == 1
    assert "offer_documents" in requests[0]["source_data"]
    assert "offer_documents" not in requests[1]["source_data"]
    assert all("part" not in r["source_data"] for r in requests)
    assert [len(r["source_data"]["requirements"]) for r in requests] == [10, 2]
    assert not project.analysis.offer_partitions
    assert not any(j.kind.startswith("offer_") for j in project.analysis.jobs.values())


def test_part_sheet_failure_never_establishes_package_silence(tmp_path):
    project = large_project()
    project.matrix = project_with_criteria().matrix

    async def silence(session, request, response):
        if request["task"] != "criterion_part_evidence":
            return response
        if session.documents[0]["document_id"] == "appendix":
            return {"entries": []}
        return {
            "entries": [
                {"criterion_id": c["id"], "fact": "Keine Aussage in diesem Teil", "evidence": []}
                for c in request["source_data"]["criteria"]
            ]
        }

    execute(project, PartClient(silence), ProjectStore(tmp_path))
    sheet = project.analysis.criterion_evidence["supplier-0"]
    assert not sheet.entries and sheet.warning
    assert len(project.analysis.criterion_part_evidence["supplier-0"]) == 2


def test_resolution_budget_halves_requirements_and_keeps_all_part_judgments(tmp_path):
    project = large_project(4)
    for r in project.requirements:
        r.text += " Montage." * 360

    async def long_reasons(session, request, response):
        for row in response["results"]:
            row["rationale"] = "Begründeter Teilbefund. " * 85
        return response

    client = PartClient(long_reasons)
    execute(project, client, ProjectStore(tmp_path))
    finals = [p for k, p in client.structured if k == "comparison_part_resolution"]
    assert len(finals) > 1
    assert {r["requirement"]["id"] for p in finals for r in p["requirements"]} == {
        r.id for r in project.requirements
    }
    assert all(len(row["packets"]) == 2 for p in finals for row in p["requirements"])
    assert len(project.results) == 4 and not open_issues(project)


def test_review_survives_incomplete_split_pair(tmp_path):
    from app.application.analysis.retrieval import review_source_fingerprint

    project, store = large_project(2), ProjectStore(tmp_path)
    execute(project, PartClient(), store)
    human = project.results[0]
    human.reviewer, human.reviewed_at = "Einkauf", "2026-11-18"
    human.rationale = "Beide Varianten fachlich geprüft."
    human.review_source_fingerprint = review_source_fingerprint(
        project, human.requirement_id, human.supplier_id
    )
    partition = project.analysis.offer_partitions[human.supplier_id]
    partition.rows.clear()

    async def invalid(session, request, response):
        return {"results": []}

    execute(project, PartClient(invalid), store)
    assert (
        project.results == [human]
        and project.results[0].rationale == "Beide Varianten fachlich geprüft."
    )


def test_resolution_must_cite_originals_supplied_for_that_requirement(tmp_path):
    project = large_project(2)

    async def local_silence(session, request, response):
        if session.documents[0]["document_id"] == "offer-0":
            response["results"][0].update(
                status="not_evidenced",
                evidence=[],
                rationale="In diesem Teil nicht belegt.",
                requirement_issue="Geltung ist unklar.",
            )
        return response

    class Resolver(PartClient):
        async def run_structured_task(self, kind, payload, schema, model):
            answer = await super().run_structured_task(kind, payload, schema, model)
            if kind == "comparison_part_resolution" and "_validation_retry" not in payload:
                answer["results"][0]["evidence"].append(
                    {"document_id": "offer-0", "section_id": "s1", "quote": "Yes."}
                )
            return answer

    client = Resolver(local_silence)
    execute(project, client, ProjectStore(tmp_path))
    finals = [p for k, p in client.structured if k == "comparison_part_resolution"]
    assert len(finals) == 2 and finals[0]["requirements"][0]["packets"][0]["requirement_issue"]
    assert "known_source_document" in str(finals[1]["_validation_retry"]["errors"])
    assert len(project.results) == 2
    row = next(r for r in project.results if r.requirement_id == "r000")
    assert {e.document_id for e in row.evidence} == {"appendix"}


def test_model_selected_package_condition_is_visible_once_in_every_part(tmp_path):
    project = large_project(1)
    condition = project.documents[1].model_copy(
        deep=True, update={"id": "terms", "name": "Bedingungen.md"}
    )
    condition.sections = [
        Section(id="term", label="Geltung", text="Preise gelten für beide Varianten.")
    ]
    project.documents.append(condition)
    project.suppliers[0].document_ids.append(condition.id)

    def plan(payload):
        ids = {b["document_id"]: b["id"] for b in payload["blocks"]}
        return {
            "complete": True,
            "parts": [
                {"block_ids": [ids["offer-0"], ids["terms"]]},
                {"block_ids": [ids["appendix"]]},
            ],
            "package_context_ids": [ids["terms"]],
        }

    client = PartClient(plan=plan)
    execute(project, client, ProjectStore(tmp_path))
    assert project.analysis.offers_complete
    assert len(client.sessions) == 2
    for session in client.sessions:
        (term,) = [
            s for d in session.documents if d["document_id"] == "terms" for s in d["sections"]
        ]
        assert term["text"] == condition.sections[0].text and term["scope"]


def test_swapped_saved_row_from_same_job_is_requested_again(tmp_path):
    project, store = large_project(2), ProjectStore(tmp_path)
    execute(project, PartClient(), store)
    rows = project.analysis.offer_partitions["supplier-0"].rows["Teil 1 von 2"]
    assert rows["r000"].job_id == rows["r001"].job_id
    rows["r000"].row = rows["r001"].row
    client = PartClient()
    execute(project, client, store)
    assert len(client.calls) == 1
    assert [r["id"] for r in client.calls[0][1]["source_data"]["requirements"]] == ["r000"]
    assert len(project.results) == 2
