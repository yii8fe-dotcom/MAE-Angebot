"""Observed live regressions: global scope inflation and synchronous error bursts."""

import asyncio
import gc
import weakref

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.pipeline.comparison_pass import compare_bundle, compare_bundles
from app.application.analysis.pipeline.document_structure import (
    SourceBundle,
    project_bundles,
    source_units,
)
from app.application.analysis.pipeline.reference_pass import reference_pass
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.domain.evidence_models import DocumentGroup, DocumentStructurePlan
from app.domain.models import Section
from app.infrastructure.budgeting import BudgetExceededError
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.work_pool import PauseRequested, bounded_map
from tests.application.evaluation.test_scoring import project_fixture


@pytest.mark.parametrize("scope", ["local", "global", "uncertain"])
def test_structure_owns_global_scope_and_extraction_uncertainty_stays_local(tmp_path, scope):
    async def scenario():
        project = project_fixture()
        document = project.documents[0]
        document.sections = [
            Section(id="global", label="Geltung", text="Alle Werte gelten bei 20 °C."),
            Section(id="local", label="Antrieb", text="Der Antrieb muss geschützt sein."),
        ]
        units = source_units(document)
        project.analysis.document_plans[document.id] = DocumentStructurePlan(
            document_id=document.id,
            fingerprint="model-plan",
            element_fingerprint=fingerprint([s.model_dump() for s in document.sections]),
            groups=[
                DocumentGroup(topic="Geltung", role="global_context", primary_ids=["global"]),
                DocumentGroup(
                    topic="Antrieb", role="uncertain", primary_ids=["local"], context_ids=["global"]
                ),
            ],
            global_context_ids=["global"],
        )

        class Model:
            async def run_structured_task(self, _kind, payload, *_):
                local = units["local"].id in payload["primary_fragment_ids"]
                return {
                    "complete": True,
                    "context_scope": scope,
                    "uncertainty": "Schutzart ist nicht angegeben." if local else "",
                    "requirements": [
                        {
                            "title": "Schutz",
                            "text": document.sections[1].text,
                            "priority": "Muss",
                            "evidence": [
                                {
                                    "document_id": document.id,
                                    "section_id": "local",
                                    "quote": document.sections[1].text,
                                }
                            ],
                        }
                    ]
                    if local
                    else [],
                }

        runner = StructuredTaskRunner(project, Model(), ProjectStore(tmp_path))
        assert await reference_pass(project, runner, project_bundles(project, [document]))
        assert project.analysis.global_reference_fragment_ids == [units["global"].id]
        assert project.analysis.requirements[0].text == document.sections[1].text
        assert project.analysis.warnings == []
        assert {c.section_id for c in project.analysis.coverage.values()} == {"global", "local"}

    asyncio.run(scenario())


@pytest.mark.parametrize("combined", [False, True])
def test_oversized_reference_does_not_recursively_split_unrelated_offer(
    tmp_path, monkeypatch, combined
):
    async def scenario():
        project = project_fixture()
        project.run.job_input_tokens = 4000
        document = project.documents[0]
        document.sections[0].text = "Der Referenzkontext bleibt unverändert erhalten. " * 500
        reference = list(source_units(document).values())
        offer = list(source_units(project.documents[1]).values())
        bundle = SourceBundle("offer", "Lieferumfang", "content", offer)
        observed = []

        class Model:
            async def run_structured_task(self, *_):
                observed.append(True)
                raise AssertionError("No impossible prompt may reach the provider")

        def wrong_split(_bundle):
            raise AssertionError("Offer splitting cannot shrink the fixed reference")

        monkeypatch.setattr(
            "app.application.analysis.pipeline.comparison_pass.split_bundle", wrong_split
        )
        runner = StructuredTaskRunner(project, Model(), ProjectStore(tmp_path))
        request = {"id": "req", "text": "Schutz", "condition_specs": [{"id": "c1"}]}
        operation = compare_bundles if combined else compare_bundle
        with pytest.raises(BudgetExceededError, match="Referenzkontext allein"):
            await operation(
                runner, request, "a", reference, [bundle, bundle] if combined else bundle
            )
        assert not observed
        assert reference[0].text == document.sections[0].text

    asyncio.run(scenario())


def test_synchronous_rejections_yield_to_pause():
    async def scenario():
        paused, started = False, []

        def pause():
            nonlocal paused
            paused = True

        async def reject(value):
            started.append(value)
            asyncio.get_running_loop().call_soon(pause)
            raise BudgetExceededError("The fixed source does not fit")

        with pytest.raises(PauseRequested):
            await bounded_map(
                range(100),
                reject,
                limit=1,
                paused=lambda: paused,
                recoverable=lambda _: True,
                allow_partial=True,
            )
        assert started == [0]

    asyncio.run(scenario())


def test_deferred_failures_release_source_frames_but_keep_feedback():
    class OriginalSource:
        pass

    async def scenario():
        references = []

        async def reject(_):
            source = OriginalSource()
            source.text = "Originalquelle " * 1000
            references.append(weakref.ref(source))
            try:
                raise BudgetExceededError("Fixed reference is too large")
            except BudgetExceededError as cause:
                error = BudgetExceededError("The complete prompt cannot fit")
                error.validation_feedback = [
                    {"field": ["source_fragments"], "rule": "input_budget"}
                ]
                raise error from cause

        outcome = await bounded_map(
            range(10), reject, limit=2, recoverable=lambda _: True, allow_partial=True
        )
        gc.collect()
        assert len(outcome.failures) == 10
        assert all(ref() is None for ref in references)
        assert all(
            error.__traceback__ is None and error.__cause__.__traceback__ is None
            for error in outcome.failures.values()
        )
        assert all(
            error.validation_feedback[0]["rule"] == "input_budget"
            for error in outcome.failures.values()
        )

    asyncio.run(scenario())
