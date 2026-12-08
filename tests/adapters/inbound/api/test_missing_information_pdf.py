import pypdfium2 as pdfium
import pytest

from app.application.workflow.demo import create_demo
from app.domain.models import Evidence, Result


def stored_project(client, status="completed"):
    project = create_demo()
    project.run.status = status
    supplier = project.suppliers[0]
    requirement = project.requirements[0]
    project.results = [
        Result(
            requirement_id=requirement.id,
            supplier_id=supplier.id,
            status="not_fulfilled",
            rationale="Die zugesagte Taktzeit überschreitet den Grenzwert.",
            clarification="Bitte eine Ausführung unter 30 Sekunden anbieten.",
            evidence=[
                Evidence(
                    document_id=supplier.document_id,
                    section_id="s2",
                    quote="Die Taktzeit beträgt 32 Sekunden.",
                )
            ],
            mode="copilot",
            model="offline-test",
        )
    ]
    client.app.state.store.save(project)
    return project


def pdf_text(content):
    with pdfium.PdfDocument(content) as document:
        return "\n".join(page.get_textpage().get_text_range() for page in document)


def test_supplier_pdf_download_is_guarded_and_deviations_are_opt_in(client):
    project = stored_project(client)
    supplier = project.suppliers[0]
    before = project.model_dump_json()
    url = f"/api/projects/{project.id}/suppliers/{supplier.id}/missing-information.pdf"

    default = client.get(url)
    assert default.status_code == 200, default.text
    assert default.headers["content-type"] == "application/pdf"
    assert default.headers["content-disposition"].endswith(
        'filename="MAE-Fehlende-Angaben-Nordwerk.pdf"'
    )
    assert (
        "Im gewählten Berichtsumfang wurden keine fehlenden oder unklaren Informationen"
        in pdf_text(default.content)
    )
    assert "überschreitet den Grenzwert" not in pdf_text(default.content)

    with_deviations = client.get(url, params={"include_deviations": "true"})
    assert with_deviations.status_code == 200
    text = pdf_text(with_deviations.content)
    assert "Bekannte Abweichungen" in text
    assert "überschreitet den Grenzwert" in text
    assert "Bitte eine Ausführung unter 30 Sekunden anbieten." in text
    assert "32 Sekunden" in text
    assert project.model_dump_json() == before


def test_supplier_pdf_download_allows_completed_with_warnings(client):
    project = stored_project(client, "completed_with_warnings")
    supplier = project.suppliers[0]

    response = client.get(
        f"/api/projects/{project.id}/suppliers/{supplier.id}/missing-information.pdf"
    )

    assert response.status_code == 200, response.text
    assert "Analyse wurde mit offenen Punkten abgeschlossen" in pdf_text(response.content)


@pytest.mark.parametrize("status", ["idle", "running", "paused", "failed", "cancelled"])
def test_supplier_pdf_rejects_nonterminal_or_unsuccessful_runs(client, status):
    project = stored_project(client, status)
    supplier = project.suppliers[0]
    response = client.get(
        f"/api/projects/{project.id}/suppliers/{supplier.id}/missing-information.pdf"
    )
    assert response.status_code == 409
    assert "Analyse" in response.json()["detail"]


def test_supplier_pdf_returns_404_for_unknown_project_or_supplier(client):
    assert (
        client.get("/api/projects/unknown/suppliers/unknown/missing-information.pdf").status_code
        == 404
    )

    project = stored_project(client)
    response = client.get(f"/api/projects/{project.id}/suppliers/unknown/missing-information.pdf")
    assert response.status_code == 404


def test_supplier_pdf_returns_readable_error_when_rendering_fails(client, monkeypatch):
    project = stored_project(client)
    supplier = project.suppliers[0]

    def fail(*_args, **_kwargs):
        raise RuntimeError("renderer internals")

    monkeypatch.setattr("app.adapters.inbound.api.downloads.render_missing_information_pdf", fail)
    response = client.get(
        f"/api/projects/{project.id}/suppliers/{supplier.id}/missing-information.pdf"
    )
    assert response.status_code == 500
    assert response.json()["detail"] == "Der PDF-Bericht konnte nicht erstellt werden."
    assert "renderer internals" not in response.text
