import asyncio
import io

import pytest
from openpyxl import load_workbook

from app.demo import create_demo, demo_assessment
from app.engine import Engine
from app.exports import export_workbook, safe_cell
from app.models import Assessment, StartRequest
from app.prompts import build_prompt, validate_assessment
from app.store import ProjectStore


def test_demo_pause_resume_complete_and_persistent(tmp_path):
    async def scenario():
        store = ProjectStore(tmp_path)
        project = create_demo()
        engine = Engine(store, demo_delay=0.001)
        request = StartRequest(mode="demo")
        engine.start(project, request)
        await asyncio.sleep(0.002)
        await engine.control(project, "pause")
        await engine.tasks[project.id]
        assert project.run.status == "paused" and 0 < len(project.results) < 48
        saved = len(project.results)
        engine.start(project, request)
        await engine.tasks[project.id]
        assert project.run.status == "completed" and len(project.results) == 48
        assert len({(r.requirement_id, r.supplier_id) for r in project.results}) == 48
        assert len(ProjectStore(tmp_path).get(project.id).results) == 48
        assert saved < len(project.results)
        book = load_workbook(io.BytesIO(export_workbook(project)))
        assert book["Vergleichsmatrix"].max_row == 13
        assert book["Bewertungen und Belege"].max_row == 49
        assert "DEMO" in book["Vergleichsmatrix"]["H2"].value
        assert book["Quellen und Lauf"]["E2"].value == "text"

    asyncio.run(scenario())


def test_cancel_keeps_checkpoint_and_server_restart_pauses(tmp_path):
    async def scenario():
        store = ProjectStore(tmp_path)
        project = create_demo()
        engine = Engine(store, demo_delay=0.01)
        engine.start(project, StartRequest(mode="demo"))
        await asyncio.sleep(0.04)
        await engine.control(project, "cancel")
        assert project.run.status == "cancelled"
        assert len(project.results) < 48
        project.run.status = "running"
        store.save(project)
        recovered = ProjectStore(tmp_path).get(project.id)
        assert recovered.run.status == "paused"
        assert len(recovered.results) == len(project.results)

    asyncio.run(scenario())


def test_every_demo_evidence_is_source_bound():
    project = create_demo()
    for i, _ in enumerate(project.requirements):
        for j, supplier in enumerate(project.suppliers):
            validate_assessment(demo_assessment(project, i, j), project, supplier.id)


def test_invented_and_other_supplier_quotes_rejected():
    project = create_demo()
    a, b = project.suppliers[:2]
    assessment = demo_assessment(project, 0, 1)
    with pytest.raises(ValueError, match="Quellenstelle"):
        validate_assessment(assessment, project, a.id)
    assessment.evidence[0].quote = "Diese Aussage steht in keiner Quelle."
    with pytest.raises(ValueError, match="Quellenstelle"):
        validate_assessment(assessment, project, b.id)


def test_status_rules_and_full_context_limit():
    project = create_demo()
    supplier = project.suppliers[0]
    with pytest.raises(ValueError, match="Beleg"):
        validate_assessment(
            Assessment(
                status="fulfilled", rationale="Es wird als erfüllt angenommen.", evidence=[]
            ),
            project,
            supplier.id,
        )
    valid = demo_assessment(project, 0, 0)
    valid.status = "contradictory"
    with pytest.raises(ValueError, match="zwei"):
        validate_assessment(valid, project, supplier.id)
    project.documents[1].sections[0].text = "Kontext " * 11000
    with pytest.raises(ValueError, match="80.000"):
        build_prompt(project, project.requirements[0].id, supplier.id)


def test_spreadsheet_formulas_are_literal_and_never_truncated():
    assert safe_cell("=HYPERLINK(1)").startswith("'=")
    with pytest.raises(ValueError, match="Zellgrenze"):
        safe_cell("x" * 32768)


def test_api_missing_auth_and_origin(client):
    status = client.post("/api/copilot/check").json()
    assert not status["connected"] and not status["configured"]
    assert (
        client.post("/api/projects/demo", headers={"origin": "https://example.org"}).status_code
        == 403
    )
    project = client.get("/api/projects/latest").json()
    assert (
        client.post(
            f"/api/projects/{project['id']}/start",
            json={"mode": "copilot", "model": "test", "consent": True},
        ).status_code
        == 400
    )
