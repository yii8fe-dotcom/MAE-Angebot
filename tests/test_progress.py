from app.adapters.inbound.api.project_view import progress_view, project_view
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.workflow.demo import create_demo


def test_progress_stamp_changes_only_on_checkpoint_and_survives_restart(tmp_path):
    project, store = create_demo(), ProjectStore(tmp_path)
    store.save(project)
    first = progress_view(project)
    assert progress_view(project) == first
    assert set(first) == {"stamp", "status"}
    project.run.status = "running"
    store.save(project)
    assert progress_view(project)["stamp"] != first["stamp"]
    running = progress_view(project)
    recovered = ProjectStore(tmp_path).get(project.id)
    assert progress_view(recovered)["status"] == "paused"
    assert progress_view(recovered)["stamp"] != running["stamp"]


def test_progress_route_is_compact_and_origin_protected(client):
    project = client.get("/api/projects/latest").json()
    url = f"/api/projects/{project['id']}/progress"
    response = client.get(url)
    assert response.status_code == 200 and len(response.content) < 300
    assert client.get(url, headers={"origin": "https://evil.example"}).status_code == 403


def test_summary_does_not_expand_new_audit_records():
    result = project_view(create_demo(), True)["analysis"]
    assert not any(k in result for k in ("mappings", "condition_plans", "claim_routes"))

    assert "stages" in result and "processing_issues" in result
