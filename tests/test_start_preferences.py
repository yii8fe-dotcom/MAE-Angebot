from app.application.workflow.engine import Engine


def test_defaults_survive_requests_without_granting_consent(client):
    def status():
        return client.get("/api/copilot/status").json()

    assert status()["start_defaults"] is None
    assert status()["profile_consent"] is False
    options = {"reasoning_effort": "high", "context_tier": "long_context"}
    defaults = {
        "model": "evaluation",
        "readerModel": "reader",
        "mappingModel": "mapping",
        "modelOptions": options,
        "readerOptions": options,
        "mappingOptions": options,
        "analysisMode": "exhaustive",
        "textConcurrency": 3,
    }
    url = "/api/copilot/start-defaults"
    assert client.put(url, json=defaults).status_code == 200
    assert client.put(url, json={**defaults, "consent": True}).status_code == 422
    assert client.put(url, json={**defaults, "textConcurrency": 7}).status_code == 422
    assert status()["start_defaults"] == defaults
    assert status()["profile_consent"] is False


def test_consent_is_explicit_revocable_and_bound_to_current_access(client, monkeypatch):
    key = "COPILOT_GITHUB_TOKEN"
    monkeypatch.setenv(key, "first-test-access")
    project = client.get("/api/projects/latest").json()
    url = f"/api/projects/{project['id']}/start"
    body = {"mode": "copilot", "model": "model", "consent": True}
    assert (
        client.post(url, json={**body, "consent": False, "consent_scope": "remember"}).status_code
        == 400
    )
    assert client.post(url, json={**body, "consent_scope": "profile"}).status_code == 412
    calls = []
    monkeypatch.setattr(Engine, "start", lambda self, project, request: calls.append(request))
    assert client.post(url, json=body).status_code == 200
    assert client.get("/api/copilot/status").json()["profile_consent"] is False
    assert client.post(url, json={**body, "consent_scope": "remember"}).status_code == 200
    assert client.get("/api/copilot/status").json()["profile_consent"] is True
    assert client.post(url, json={**body, "consent_scope": "profile"}).status_code == 200
    monkeypatch.setenv(key, "second-test-access")
    assert client.get("/api/copilot/status").json()["profile_consent"] is False
    assert client.post(url, json={**body, "consent_scope": "profile"}).status_code == 412
    monkeypatch.setenv(key, "first-test-access")
    assert client.delete("/api/copilot/start-consent").status_code == 200
    assert client.post(url, json={**body, "consent_scope": "profile"}).status_code == 412
    assert [call.consent_scope for call in calls] == ["once", "remember", "profile"]
