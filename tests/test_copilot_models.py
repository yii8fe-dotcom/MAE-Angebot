import asyncio
from types import SimpleNamespace

import pytest
from copilot.generated.rpc import Model

from app.adapters.outbound.copilot.copilot_adapter import check_connection
from app.adapters.outbound.copilot.copilot_models import (
    available_models,
    model_choice,
    model_limits,
    validate_options,
)
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.tasks.structured_tasks import isolated_json_call
from app.application.ports import model_provider
from app.application.workflow.demo import create_demo
from app.application.workflow.engine import Engine
from app.domain.models import StartRequest


def model_fixture(**changes):
    return Model.from_dict(
        {
            "id": "fixture",
            "name": "Fixture",
            "capabilities": {
                "supports": {"vision": True, "reasoning_effort": True},
                "limits": {"max_context_window_tokens": 1000000, "max_output_tokens": 32000},
            },
            "supportedReasoningEfforts": ["low", "medium", "high"],
            "defaultReasoningEffort": "medium",
            "billing": {
                "tokenPrices": {
                    "maxPromptTokens": 168000,
                    "longContext": {"maxPromptTokens": 968000},
                }
            },
            **changes,
        }
    )


class CatalogueClient:
    def __init__(self, models):
        self.models = models
        self.stopped = False
        self.rpc = SimpleNamespace(models=SimpleNamespace(list=self.list))

    async def start(self):
        pass

    async def stop(self):
        self.stopped = True

    async def get_auth_status(self):
        return SimpleNamespace(isAuthenticated=True)

    async def list(self, params):
        self.params = params
        return SimpleNamespace(models=self.models)


def test_account_catalogue_preserves_options_and_enforces_policy(monkeypatch):
    client = CatalogueClient(
        [model_fixture(), model_fixture(id="blocked", policy={"state": "disabled"})]
    )
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "test-credential")
    models = asyncio.run(available_models(client))
    assert list(models) == ["fixture"]
    assert client.params.git_hub_token == "test-credential"
    choice = model_choice(models["fixture"])
    assert choice["supported_reasoning_efforts"] == ["low", "medium", "high"]
    assert choice["default_reasoning_effort"] == "medium"
    assert choice["vision"] is True
    assert [tier["context_tokens"] for tier in choice["context_tiers"]] == [200000, 1000000]


def test_long_context_is_not_inferred_from_name_or_standard_window():
    model = model_fixture(billing=None, supportedContextTiers=["default", "long_context"])
    assert model_limits(model, "long_context")["context_tokens"] is None
    assert model_limits(model)["context_tokens"] == 1000000
    no_tiers = model_fixture(billing=None, id="fake-1m-long-context")
    assert [t["id"] for t in model_choice(no_tiers)["context_tiers"]] == ["default"]


def test_legacy_context_max_is_an_input_limit():
    model = model_fixture(
        billing={"tokenPrices": {"contextMax": 168000, "longContext": {"contextMax": 968000}}}
    )
    assert model_limits(model)["context_tokens"] == 200000
    assert model_limits(model, "long_context")["context_tokens"] == 1000000


def test_price_metadata_never_widens_explicit_smaller_total_context():
    model = model_fixture(
        capabilities={"limits": {"max_context_window_tokens": 180000, "max_output_tokens": 32000}}
    )
    assert model_limits(model)["context_tokens"] == 180000
    assert model_limits(model)["max_prompt_tokens"] == 168000


@pytest.mark.parametrize(
    "options",
    [
        {"reasoning_effort": "max", "context_tier": "default"},
        {"reasoning_effort": None, "context_tier": "long_context"},
    ],
)
def test_unsupported_options_are_rejected(options):
    with pytest.raises(ValueError, match="nicht verfügbar"):
        validate_options(model_fixture(billing=None), options)


def test_auto_only_explains_the_student_plan_without_inventing_options(monkeypatch):
    client = CatalogueClient(
        [
            Model.from_dict(
                {
                    "id": "auto",
                    "name": "Auto",
                    "capabilities": {"limits": {"max_context_window_tokens": 0}, "supports": {}},
                }
            )
        ]
    )
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "test-credential")
    monkeypatch.setattr("app.adapters.outbound.copilot.copilot_adapter.new_client", lambda: client)
    result = asyncio.run(check_connection())
    assert result["connected"] is True and result["catalogue_available"] is False
    assert "nur Auto" in result["message"]
    assert "Student" in result["message"]
    assert result["models"][0]["vision"] is None
    assert result["models"][0]["context_tokens"] is None
    assert "test-credential" not in str(result)
    assert client.stopped


def test_token_is_tested_with_copilot_even_if_the_runtime_reports_no_login(monkeypatch, caplog):
    class NoRuntimeLogin(CatalogueClient):
        async def get_auth_status(self):
            return SimpleNamespace(
                isAuthenticated=False,
                authType="token",
                host="https://github.com",
                statusMessage="Could not fetch Copilot user info",
            )

    client = NoRuntimeLogin([model_fixture()])
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "test-credential")
    monkeypatch.setattr("app.adapters.outbound.copilot.copilot_adapter.new_client", lambda: client)
    with caplog.at_level("INFO", logger="app.adapters.outbound.copilot.copilot_adapter"):
        result = asyncio.run(check_connection())
    assert result["connected"] is True
    assert result["message"] == "GitHub Copilot ist verbunden."
    assert client.params.git_hub_token == "test-credential"
    # The runtime's own view is kept for support, with its reason and host.
    logged = caplog.text
    assert "angemeldet=False" in logged and "https://github.com" in logged
    assert "Could not fetch Copilot user info" in logged and "test-credential" not in logged


def test_token_rejected_by_copilot_reports_the_access_refusal(monkeypatch):
    class Rejecting(CatalogueClient):
        async def list(self, params):
            raise RuntimeError("HTTP 401 Bad credentials test-credential")

    client = Rejecting([])
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "test-credential")
    monkeypatch.setattr("app.adapters.outbound.copilot.copilot_adapter.new_client", lambda: client)
    result = asyncio.run(check_connection())
    assert result["connected"] is False
    assert result["message"].startswith("Copilot lehnt den Zugriff ab.")
    assert "test-credential" not in str(result)
    assert client.stopped


@pytest.mark.parametrize(
    "message, expected",
    [
        ("HTTP 407 Proxy Authentication Required", "Proxy"),
        ("error sending request: proxy error", "Proxy"),
        ("certificate verify failed: unable to get local issuer certificate", "Zertifikat"),
        ("TLS certificate rejected by local policy", "Zertifikat"),
        ("Not authenticated", "lehnt den Zugriff ab"),
        ("HTTP 429 Too Many Requests", "Nutzungslimit"),
        # "429" inside a larger number is not a rate limit.
        ("prompt token count of 142900 exceeds the limit of 128000", "Dokumentumfang"),
        ("request C429:1F2A failed: connection reset", "fehlgeschlagen"),
        ("context deadline exceeded", "fehlgeschlagen"),
        # Numbers that only look like status codes.
        ("upstream timed out after 407 ms", "fehlgeschlagen"),
        ("streamed 500 tokens then the request failed", "fehlgeschlagen"),
        ("HTTP 503 authentication service unavailable", "nicht erreichbar"),
        ("HTTP 503; Last error: HTTP 403 forbidden", "lehnt den Zugriff ab"),
    ],
)
def test_friendly_error_names_the_real_cause(message, expected):
    from app.adapters.outbound.copilot.copilot_adapter import friendly_error

    text = friendly_error(Exception(message))
    assert expected in text
    if expected in ("Proxy", "Zertifikat"):
        assert "lehnt den Zugriff ab" not in text and "Am GitHub-Zugang liegt das nicht" in text


def test_catalogue_uses_the_token_the_runtime_was_started_with(monkeypatch):
    client = CatalogueClient([model_fixture()])
    client._mae_github_token = "runtime-credential"
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "changed-credential")
    asyncio.run(available_models(client))
    assert client.params.git_hub_token == "runtime-credential"


def test_credential_generation_changes_with_the_token_and_reveals_nothing(monkeypatch):
    from app.adapters.outbound.copilot.copilot_adapter import (
        credential_generation,
        credential_stamp,
    )

    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", " first-credential ")
    first = credential_generation()
    assert first and first == credential_generation()
    assert "first-credential" not in first and first not in credential_stamp()
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "second-credential")
    assert credential_generation() not in ("", first)
    monkeypatch.delenv("COPILOT_GITHUB_TOKEN")
    assert credential_generation() == "" and credential_stamp() == ""


def test_a_token_changed_during_the_check_does_not_get_the_old_result(client, monkeypatch):
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "first-credential")

    async def check_then_rotate():
        monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "second-credential")
        return {"configured": True, "connected": True, "models": [{"id": "x"}], "message": "ok"}

    monkeypatch.setattr("app.adapters.inbound.api.connection.check_connection", check_then_rotate)
    before = client.get("/api/copilot/status").json()["credential"]
    result = client.post("/api/copilot/check").json()
    assert result["connected"] is False and "während der Prüfung geändert" in result["message"]
    assert result["credential"] not in ("", before)


def test_an_unreadable_consent_file_never_breaks_the_check(client, monkeypatch):
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "first-credential")

    async def connected():
        return {"configured": True, "connected": True, "models": [], "message": "ok"}

    monkeypatch.setattr("app.adapters.inbound.api.connection.check_connection", connected)
    consent = client.app.state.store.directory / "preferences" / "copilot-consent-v1"
    consent.parent.mkdir(parents=True, exist_ok=True)
    consent.write_bytes(b"\xff\xfe\xfa")
    response = client.post("/api/copilot/check")
    assert response.status_code == 200
    assert response.json()["connected"] is True and response.json()["profile_consent"] is False


def test_proxy_and_server_errors_are_neither_retried_wrongly_nor_refusals():
    from app.application.analysis.tasks.structured_tasks import (
        provider_failure_reason,
        transient_error,
    )

    assert not transient_error(ConnectionError("Proxy Authentication Required"))
    assert provider_failure_reason(ConnectionError("HTTP 407")) == "proxy_auth"
    assert not transient_error(ConnectionError("HTTP 407"))
    assert (
        provider_failure_reason(Exception("HTTP 503 authentication service unavailable")) != "auth"
    )
    assert transient_error(ConnectionError("connection reset by peer"))


def test_classic_token_gets_its_own_message():
    from app.adapters.inbound.desktop.desktop_settings import validate_token

    with pytest.raises(ValueError, match="klassischer Token"):
        validate_token("ghp_" + "a" * 36)
    with pytest.raises(ValueError, match="github_pat_"):
        validate_token("mein-passwort")
    assert validate_token(" github_pat_" + "a" * 30 + " ") == "github_pat_" + "a" * 30


def test_creation_failure_is_sanitized(monkeypatch):
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "test-credential")

    def fail():
        raise RuntimeError("failed test-credential")

    monkeypatch.setattr("app.adapters.outbound.copilot.copilot_adapter.new_client", fail)
    result = asyncio.run(check_connection())
    assert not result["connected"]
    assert "test-credential" not in str(result)


@pytest.mark.parametrize("effort, timeout", [("high", 600), ("max", 600)])
def test_effort_and_context_reach_the_isolated_sdk_session(effort, timeout):
    received = {}

    class Session:
        async def send_and_wait(self, *_args, **_kwargs):
            received.update(_kwargs)
            return SimpleNamespace(data=SimpleNamespace(content='{"complete":true}'))

        async def disconnect(self):
            pass

    class Client:
        async def create_session(self, **options):
            self.options = options
            return Session()

    client = Client()
    asyncio.run(
        isolated_json_call(
            client,
            "fixture",
            "mapping",
            {},
            "prompt",
            {},
            reasoning_effort=effort,
            context_tier="long_context",
        )
    )
    assert client.options["reasoning_effort"] == effort
    assert received["timeout"] == timeout
    assert client.options["context_tier"] == "long_context"
    assert client.options["available_tools"] == []
    assert client.options["enable_session_store"] is False


@pytest.mark.parametrize("reader_changed", [False, True])
def test_settings_change_versions_and_only_rereads_affected_pdfs(
    tmp_path, monkeypatch, reader_changed
):
    async def scenario():
        store = ProjectStore(tmp_path)
        project = create_demo()
        project.run.model = project.run.reader_model = "fixture"
        document = next(d for d in project.documents if d.kind == "reference")
        document.reader = "copilot_vision"
        document.reader_model = "fixture"
        original_sections = list(document.sections)
        store.save(project)
        client = CatalogueClient([model_fixture()])
        monkeypatch.setattr(model_provider(), "new_client", lambda: client)

        async def pause(current, *_):
            current.run.status = "paused"
            return False

        monkeypatch.setattr("app.application.workflow.engine.prepare_documents", pause)
        request = StartRequest(
            mode="copilot",
            model="fixture",
            reader_model="fixture",
            consent=True,
            reasoning_effort="high",
            context_tier="long_context",
            reader_reasoning_effort="low" if reader_changed else None,
        )
        engine = Engine(store)
        engine.start(project, request)
        await engine.tasks[project.id]
        assert project.run.status == "paused", project.run.error
        assert project.revision == 2
        assert project.run.reasoning_effort == "high" and project.run.context_tier == "long_context"
        assert project.run.context_tokens == 1000000
        assert project.run.reader_reasoning_effort == request.reader_reasoning_effort
        assert document.sections == ([] if reader_changed else original_sections)
        restored = ProjectStore(tmp_path).get(project.id)
        assert restored.run.model_dump(exclude={"updated_at"}) == project.run.model_dump(
            exclude={"updated_at"}
        )

    asyncio.run(scenario())


def test_invalid_effort_stops_before_any_document_is_sent(tmp_path, monkeypatch):
    async def scenario():
        client = CatalogueClient([model_fixture()])
        monkeypatch.setattr(model_provider(), "new_client", lambda: client)

        async def forbidden(*_):
            pytest.fail("Documents must not be sent with invalid model options")

        monkeypatch.setattr("app.application.workflow.engine.prepare_documents", forbidden)
        project = create_demo()
        engine = Engine(ProjectStore(tmp_path))
        engine.start(
            project,
            StartRequest(mode="copilot", model="fixture", consent=True, reasoning_effort="max"),
        )
        await engine.tasks[project.id]
        assert project.run.status == "failed" and "Effort" in project.run.error

    asyncio.run(scenario())
