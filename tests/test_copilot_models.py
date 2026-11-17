import asyncio
from types import SimpleNamespace

import pytest
from copilot.generated.rpc import Model

from app.copilot_adapter import check_connection
from app.copilot_models import (
    AUTO_LIMITS_SOURCE,
    available_models,
    model_choice,
    model_limits,
    resolve_budgets,
    validate_options,
    work_limits,
)
from app.demo import create_demo
from app.engine import Engine
from app.models import StartRequest
from app.store import ProjectStore
from app.structured_tasks import isolated_json_call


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
    monkeypatch.setattr("app.copilot_adapter.new_client", lambda: client)
    result = asyncio.run(check_connection())
    assert result["connected"] is True and result["catalogue_available"] is False
    assert "nur Auto" in result["message"]
    assert "Student" in result["message"]
    assert result["models"][0]["vision"] is None
    assert result["models"][0]["context_tokens"] is None
    assert "test-credential" not in str(result)
    assert client.stopped


def test_creation_failure_is_sanitized(monkeypatch):
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "test-credential")

    def fail():
        raise RuntimeError("failed test-credential")

    monkeypatch.setattr("app.copilot_adapter.new_client", fail)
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
        monkeypatch.setattr("app.engine.new_client", lambda: client)

        async def pause(current, *_):
            current.run.status = "paused"
            return False

        monkeypatch.setattr("app.engine.prepare_documents", pause)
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
        monkeypatch.setattr("app.engine.new_client", lambda: client)

        async def forbidden(*_):
            pytest.fail("Documents must not be sent with invalid model options")

        monkeypatch.setattr("app.engine.prepare_documents", forbidden)
        project = create_demo()
        engine = Engine(ProjectStore(tmp_path))
        engine.start(
            project,
            StartRequest(mode="copilot", model="fixture", consent=True, reasoning_effort="max"),
        )
        await engine.tasks[project.id]
        assert project.run.status == "failed" and "Effort" in project.run.error

    asyncio.run(scenario())


def bare_model(identifier, limits=None):
    return Model.from_dict(
        {
            "id": identifier,
            "name": identifier,
            "capabilities": {"limits": limits or {"max_context_window_tokens": 0}, "supports": {}},
        }
    )


def test_bare_auto_works_within_conservative_labelled_limits():
    budgets = resolve_budgets(work_limits(bare_model("auto")))
    assert budgets["limits_source"] == AUTO_LIMITS_SOURCE
    # 80k context minus the 8k context reserve and the 8k answer reserve.
    assert budgets["output_tokens"] == 8192 and budgets["job_input_tokens"] == 63615
    # The connection view still reports what the provider said: nothing.
    assert model_choice(bare_model("auto"))["context_tokens"] is None


def test_reported_limits_win_and_other_models_still_need_metadata():
    reported = bare_model(
        "auto",
        {
            "max_context_window_tokens": 200000,
            "max_prompt_tokens": 150000,
            "max_output_tokens": 32000,
        },
    )
    budgets = resolve_budgets(work_limits(reported))
    assert budgets["limits_source"] == "copilot-model-metadata"
    assert budgets["output_tokens"] == 32000
    with pytest.raises(ValueError, match="keine nutzbare Ausgabegrenze"):
        resolve_budgets(work_limits(bare_model("gpt-unknown")))
