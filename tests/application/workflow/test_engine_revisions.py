import asyncio
from types import SimpleNamespace

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.prompts.prompt_registry import prompt_version
from app.application.ports import model_provider
from app.application.workflow.demo import create_demo
from app.application.workflow.engine import Engine, start_impact
from app.application.workflow.project_changes import record_change
from app.domain.models import StartRequest


def test_switch_to_batches_archives_and_retires_the_legacy_claim_index(tmp_path, monkeypatch):
    from tests.application.analysis.pipeline.test_evidence_pipeline import fixture_project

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
    from app.application.analysis.pipeline.evidence_pipeline import EVIDENCE_VERSION
    from app.application.analysis.retrieval import review_source_fingerprint
    from app.domain.models import Result
    from tests.application.analysis.pipeline.test_evidence_pipeline import fixture_project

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


@pytest.mark.parametrize(
    ("options", "discard", "reread"),
    [
        (
            {
                "mapping_model": "mapping",
                "mapping_reasoning_effort": "high",
                "mapping_context_tier": "long_context",
            },
            False,
            False,
        ),
        (
            {
                "text_concurrency": 4,
                "job_input_tokens": 30000,
                "output_tokens": 4000,
                "budget_strategy": "utf8-bound",
                "comparison_batch_size": 4,
                "comparison_session_limit": 40,
            },
            False,
            False,
        ),
        ({"scoring_model": "points", "scoring_reasoning_effort": "high"}, False, False),
        ({"reader_model": "another-reader"}, False, True),
        ({"model": "another-model"}, True, False),
        ({"reasoning_effort": "high"}, True, False),
        ({"context_tier": "long_context"}, True, False),
        ({"analysis_mode": "exhaustive"}, True, False),
    ],
)
def test_start_matches_preview_for_comparison_and_reader_settings(
    tmp_path, monkeypatch, options, discard, reread
):
    from app.domain.evidence_models import ComparisonReceipt
    from tests.application.evaluation.test_scoring import project_fixture

    async def pause(self, current):
        current.run.status = "paused"
        self.store.save(current)

    monkeypatch.setattr(Engine, "_run", pause)

    async def scenario():
        project, store = project_fixture(), ProjectStore(tmp_path)
        project.run.model = "model"
        project.run.reader_model = "reader"
        project.run.analysis_mode = "catalogue_batched"
        offer = project.documents[1]
        offer.reader = "copilot_vision"
        offer.reader_model = "reader"
        offer.page_count = 1
        for row in project.results:
            row.prompt_version = prompt_version("comparison_batch")
        outdated = project.results[0].model_copy(
            update={"requirement_id": "earlier-instruction", "prompt_version": "comparison_batch:1"}
        )
        rows = project.results.copy()
        project.results.append(outdated)
        receipts = {
            "stored": ComparisonReceipt(
                input_fingerprint="input", output_fingerprint="output", job_id="job"
            )
        }
        project.analysis.comparison_receipts = receipts.copy()
        store.save(project)
        request = StartRequest(
            **(
                {"mode": "copilot", "consent": True, "model": "model", "reader_model": "reader"}
                | options
            )
        )
        impact = start_impact(project, request)
        engine = Engine(store)
        engine.start(project, request)
        await engine.tasks[project.id]
        assert project.results == ([] if discard else rows)
        assert project.analysis.comparison_receipts == ({} if discard else receipts)
        assert impact["results_kept"] == len(project.results)
        # A machine result of an earlier comparison instruction is predicted and dropped.
        assert impact["results_reset"] == len(rows) + 1 - len(project.results)
        assert impact["settings_changed"] == discard
        assert impact["pages_to_read"] == int(reread)
        assert offer.read_complete != reread
        assert bool(offer.sections) != reread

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

        monkeypatch.setattr(model_provider(), "new_client", Client)
        monkeypatch.setattr(
            model_provider(),
            "model_limits",
            lambda *_: {
                "context_tokens": 32000,
                "max_prompt_tokens": None,
                "max_output_tokens": 8192,
            },
        )
        monkeypatch.setattr("app.application.workflow.engine.prepare_documents", prepare)
        monkeypatch.setattr(model_provider(), "stop_client", close)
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
