import asyncio
import json
from uuid import uuid4

from app.adapters.outbound.copilot.copilot_adapter import stop_client
from app.infrastructure.diagnostics.diagnostics import diagnostic_run, export_diagnostics, operation


def test_diagnostic_download_is_separate_from_project_content(client):
    project = client.app.state.store.latest()
    project.name = "CONFIDENTIAL supplier offer"
    root = client.app.state.store.directory
    with diagnostic_run(root, project.id, "run-test", model="test-model"):
        try:
            with operation("session.send", timeout_seconds=150):
                raise TimeoutError("Timeout after 150s waiting for session.idle")
        except TimeoutError:
            pass

    response = client.get(f"/api/projects/{project.id}/diagnostics")
    assert response.status_code == 200
    assert response.headers["content-disposition"] == 'attachment; filename="MAE-Diagnose.json"'
    assert response.headers["cache-control"] == "no-store"
    report = response.json()
    assert report["schema_version"] >= 1
    assert report["runs"]
    assert "session.send" in response.text
    assert "TimeoutError" in response.text
    assert "CONFIDENTIAL" not in response.text
    assert "requirements" not in report
    assert "documents" not in report


def test_diagnostic_download_missing_project_and_foreign_origin(client):
    assert client.get("/api/projects/missing/diagnostics").status_code == 404
    project = client.app.state.store.latest()
    url = f"/api/projects/{project.id}/diagnostics"
    assert client.get(url, headers={"origin": "https://untrusted.example"}).status_code == 403
    empty = client.get(url).json()
    assert empty["runs"] == []


def test_cleanup_failure_is_recorded_even_when_force_stop_recovers(tmp_path):
    class Client:
        stopped = False

        async def stop(self):
            raise ConnectionResetError("connection reset; confidential provider response")

        async def force_stop(self):
            self.stopped = True

    client = Client()
    project_id = str(uuid4())
    with diagnostic_run(tmp_path, project_id, "run-cleanup"):
        asyncio.run(stop_client(client))
    assert client.stopped
    report = json.dumps(export_diagnostics(tmp_path, project_id))
    assert "client.stop" in report
    assert "client.force_stop" in report
    assert "ConnectionResetError" in report
    assert "confidential provider response" not in report
