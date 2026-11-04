import asyncio
from types import SimpleNamespace

import pytest

from app.demo import create_demo
from app.engine import Engine
from app.models import StartRequest
from app.project_changes import record_change
from app.store import ProjectStore


def test_switch_to_batches_archives_and_retires_the_legacy_claim_index(tmp_path, monkeypatch):
    from test_evidence_pipeline import fixture_project

    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        project.run.status = "completed"
        project.analysis.candidate_graph = {"old-requirement": ["old-offer-fragment"]}
        project.analysis.uncertain_offer_fragment_ids = ["old-offer-fragment"]
        store.save(project)

        async def pause(self, current):
            current.run.status = "paused"
            self.store.save(current)

        monkeypatch.setattr(Engine, "_run", pause)
        engine = Engine(store)
        engine.start(project, StartRequest(mode="copilot", model=project.run.model, consent=True))
        await engine.tasks[project.id]
        assert project.run.analysis_mode == "catalogue_batched"
        assert not project.analysis.candidate_graph
        assert not project.analysis.uncertain_offer_fragment_ids
        previous = store.revision(project.id, 1)
        assert previous["analysis"]["candidate_graph"] == {
            "old-requirement": ["old-offer-fragment"]
        }
        assert previous["run"]["analysis_mode"] == "targeted"

    asyncio.run(scenario())


@pytest.mark.parametrize("reviewed", [False, True])
def test_pipeline_upgrade_archives_old_results_once_and_preserves_source_bound_review(
    tmp_path, monkeypatch, reviewed
):
    from test_evidence_pipeline import fixture_project

    from app.evidence_pipeline import EVIDENCE_VERSION
    from app.models import Result
    from app.retrieval import review_source_fingerprint

    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        project.run.status = "completed"
        project.analysis.version = "mea-evidence-v2"
        project.analysis.fingerprint = "legacy-analysis"
        result = Result(
            requirement_id=project.requirements[0].id,
            supplier_id="supplier",
            status="not_evidenced",
            rationale="Legacy aggregate for audit.",
            evidence=[],
            mode="copilot",
            model=project.run.model,
        )
        if reviewed:
            result.reviewer = "Reviewer"
            result.reviewed_at = "2026-09-14T09:00:00Z"
            result.review_source_fingerprint = review_source_fingerprint(
                project, result.requirement_id, result.supplier_id
            )
        project.results = [result]
        store.save(project)

        async def pause(self, current):
            current.run.status = "paused"
            self.store.save(current)

        monkeypatch.setattr(Engine, "_run", pause)
        engine = Engine(store)
        request = StartRequest(
            mode="copilot",
            model=project.run.model,
            consent=True,
            budget_strategy=project.run.budget_strategy,
            analysis_mode=project.run.analysis_mode,
        )
        engine.start(project, request)
        await engine.tasks[project.id]
        assert len(store.revisions(project.id)) == 1
        assert project.analysis.version == EVIDENCE_VERSION
        assert len(project.results) == int(reviewed)
        assert store.revision(project.id, 1)["results"][0]["rationale"] == result.rationale
        engine.start(project, request)
        await engine.tasks[project.id]
        assert len(store.revisions(project.id)) == 1

    asyncio.run(scenario())


def test_sdk_shutdown_cannot_overwrite_review_after_pause(tmp_path, monkeypatch):
    async def scenario():
        store = ProjectStore(tmp_path)
        project = create_demo()
        closing, release = asyncio.Event(), asyncio.Event()

        class Client:
            def __init__(self):
                self.rpc = SimpleNamespace(models=SimpleNamespace(list=self.models))

            async def start(self):
                pass

            async def models(self, _):
                return SimpleNamespace(
                    models=[
                        SimpleNamespace(
                            id="test-model", name="Test", policy=None, capabilities=None
                        )
                    ]
                )

        async def prepare(current, *_):
            current.run.status = "paused"
            store.save(current)
            return False

        async def close(_):
            closing.set()
            await release.wait()

        monkeypatch.setattr("app.engine.new_client", Client)
        monkeypatch.setattr(
            "app.engine.model_limits",
            lambda *_: {
                "context_tokens": 32000,
                "max_prompt_tokens": None,
                "max_output_tokens": 8192,
            },
        )
        monkeypatch.setattr("app.engine.prepare_documents", prepare)
        monkeypatch.setattr("app.engine.stop_client", close)
        engine = Engine(store)
        engine.start(project, StartRequest(mode="copilot", model="test-model", consent=True))
        await closing.wait()
        updated = project.model_copy(deep=True)
        updated.name = "Reviewed while provider session closes"
        record_change(store, project, updated, "Human review")
        release.set()
        await engine.tasks[project.id]
        assert store.get(project.id) is updated
        restored = ProjectStore(tmp_path).get(project.id)
        assert restored.name == updated.name and restored.revision == updated.revision

    asyncio.run(scenario())
