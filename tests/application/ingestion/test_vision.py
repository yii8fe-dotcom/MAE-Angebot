import asyncio
import base64
import json
from types import SimpleNamespace

import pytest

from app.adapters.outbound.documents.documents import read_document
from app.adapters.outbound.documents.pdf_assets import render_page
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.ingestion.vision_reader import parse_page_reading, read_page
from app.application.ports import model_provider
from app.application.workflow.demo import create_demo
from app.application.workflow.engine import Engine
from app.domain.models import Evidence, Result, StartRequest


def test_exhausted_vision_timeout_keeps_next_independent_unit_running(tmp_path, monkeypatch):
    from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
    from app.application.ingestion.vision_reader import read_visual
    from app.domain.models import Run
    from app.domain.processing_issues import open_issues

    async def scenario():
        calls = []

        async def single(client, image, model, system, prompt, **options):
            calls.append(prompt)
            if prompt == "first":
                raise TimeoutError("Timeout after 600s waiting for session.idle")
            return "Valid second image"

        monkeypatch.setattr("app.application.ingestion.vision_reader._read_visual_once", single)
        monkeypatch.setattr("app.application.ingestion.vision_reader.retry_delay", lambda *args: 0)
        project = create_demo()
        project.run = Run(
            model="chosen-model",
            text_concurrency=1,
            context_tokens=328000,
            job_input_tokens=200000,
            output_tokens=128000,
        )
        runner = StructuredTaskRunner(project, object(), ProjectStore(tmp_path))

        async def operation(prompt):
            return await read_visual(object(), b"image", project.run.model, "system", prompt)

        values = await runner.collect(
            ["first", "second"], operation, phase="document_reading", key=str
        )
        assert values == [("second", "Valid second image")]
        assert calls == ["first", "first", "first", "second"]
        assert len(open_issues(project)) == 1 and open_issues(project)[0].attempts == 3

    asyncio.run(scenario())


def test_image_invalid_response_evidence_survives_provider_failure(monkeypatch):
    from app.application.analysis.tasks.structured_tasks import ProviderTaskError
    from app.application.ingestion.vision_reader import (
        WordImageReading,
        validate_word_reading,
        validated_visual,
    )

    async def scenario():
        calls = []

        async def read(*args, **kwargs):
            calls.append(args[4])
            if len(calls) == 1:
                return '{"complete":true}'
            failure = ProviderTaskError(
                "Timeout",
                recoverable_for_item=True,
                provider_failure_reason="request_timeout",
                retry_exhaustion="application_attempt_limit",
            )
            failure.response_attempts = 3
            raise failure

        monkeypatch.setattr("app.application.ingestion.vision_reader.read_visual", read)
        with pytest.raises(ProviderTaskError) as caught:
            await validated_visual(
                object(),
                b"image",
                "chosen-model",
                "system",
                "Read",
                WordImageReading,
                validate_word_reading,
            )
        assert "Output schema" in calls[0]
        assert caught.value.response_attempts == 4
        assert caught.value.reading_attempts[0]["feedback"][0]["rule"] == "missing"
        assert "rejected_answer" in caught.value.reading_attempts[1]["prompt"]

    asyncio.run(scenario())


class FakeSession:
    def __init__(self, owner):
        self.owner = owner

    async def send_and_wait(self, prompt, **kwargs):
        self.owner.calls.append((prompt, kwargs))
        if "attachments" in kwargs:
            value = {"markdown": "Die Taktzeit ist 28 Sekunden.", "warnings": [], "is_blank": False}
        else:
            payload = json.loads(prompt.split("\n", 1)[1].split("\n\nOutput schema:", 1)[0])
            offer = next(d for d in payload["source_data"] if d["kind"] == "offer")
            section = offer["sections"][0]
            value = {
                "status": "fulfilled",
                "rationale": "Die zugesagten 28 Sekunden unterschreiten die Grenze von 30 Sekunden.",
                "evidence": [
                    {
                        "document_id": offer["document_id"],
                        "section_id": section["id"],
                        "quote": section["text"],
                    }
                ],
                "clarification": "",
            }
        return SimpleNamespace(data=SimpleNamespace(content=json.dumps(value)))

    async def disconnect(self):
        self.owner.disconnected += 1

    async def abort(self):
        self.owner.aborted += 1


class FakeClient:
    def __init__(self, vision=True):
        self.calls, self.configs = [], []
        self.disconnected, self.aborted = 0, 0
        self.vision = vision
        self.rpc = SimpleNamespace(models=SimpleNamespace(list=self.models))

    async def start(self):
        pass

    async def stop(self):
        pass

    async def models(self, _):
        return SimpleNamespace(
            models=[
                SimpleNamespace(
                    id="test-vision",
                    name="Test Vision",
                    policy=None,
                    capabilities=SimpleNamespace(
                        supports=SimpleNamespace(vision=self.vision),
                        limits=SimpleNamespace(
                            max_context_window_tokens=200000, max_output_tokens=32768
                        ),
                    ),
                )
            ]
        )

    async def create_session(self, **kwargs):
        self.configs.append(kwargs)
        return FakeSession(self)


@pytest.mark.parametrize("effort, timeout", [("high", 600), ("max", 600)])
def test_page_reaches_copilot_as_actual_png(scan_pdf, tmp_path, effort, timeout):
    doc = read_document("S.pdf", scan_pdf, "reference", root=tmp_path)
    fake = FakeClient()
    section, warnings = asyncio.run(
        read_page(
            fake,
            doc,
            2,
            "test-vision",
            tmp_path,
            reasoning_effort=effort,
            context_tier="long_context",
        )
    )
    attachment = fake.calls[0][1]["attachments"][0]
    assert attachment["type"] == "blob" and attachment["mimeType"] == "image/png"
    image = base64.b64decode(attachment["data"])
    assert image == render_page(doc, 2, tmp_path).read_bytes()
    assert section.id == "p2" and "28 Sekunden" in section.text
    assert section.reader_metadata["model"] == "test-vision"
    assert len(section.reader_metadata["image_sha256"]) == 64
    from app.application.analysis.prompts.prompt_registry import prompt_version

    assert section.reader_metadata["prompt_version"] == prompt_version("vision")
    assert not warnings and fake.disconnected == 1
    assert fake.configs[0]["available_tools"] == []
    assert not fake.configs[0]["enable_session_store"]
    assert fake.configs[0]["reasoning_effort"] == effort
    assert fake.calls[0][1]["timeout"] == timeout
    assert fake.configs[0]["context_tier"] == "long_context"


def test_max_effort_vision_cancellation_aborts_without_waiting_for_deadline(scan_pdf, tmp_path):
    async def scenario():
        entered = asyncio.Event()
        fake = FakeClient()

        class WaitingSession(FakeSession):
            async def send_and_wait(self, prompt, **kwargs):
                assert kwargs["timeout"] == 600
                entered.set()
                await asyncio.Event().wait()

        async def create(**_kwargs):
            return WaitingSession(fake)

        fake.create_session = create
        doc = read_document("S.pdf", scan_pdf, "reference", root=tmp_path)
        task = asyncio.create_task(
            read_page(fake, doc, 1, "test-vision", tmp_path, reasoning_effort="max")
        )
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert fake.aborted == fake.disconnected == 1
        assert not doc.read_complete and not doc.sections

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        '{"markdown":"","warnings":[],"is_blank":false}',
        '{"markdown":"Text","warnings":[],"is_blank":true}',
    ],
)
def test_bad_vision_reply_cannot_mark_page_complete(content):
    with pytest.raises(ValueError):
        parse_page_reading(content)


def test_full_pipeline_reads_all_pages_before_comparison(scan_pdf, tmp_path, monkeypatch):
    project = create_demo()
    project.is_demo = False
    project.requirements = project.requirements[:1]
    project.suppliers = project.suppliers[:1]
    reference = read_document("R.pdf", scan_pdf, "reference", root=tmp_path)
    offer = read_document("A.pdf", scan_pdf, "offer", root=tmp_path)
    project.documents = [project.documents[0], reference, offer]
    project.suppliers[0].document_id = offer.id
    fake = FakeClient()
    monkeypatch.setattr(model_provider(), "new_client", lambda: fake)

    async def pause_after_page(*args, **kwargs):
        result = await read_page(*args, **kwargs)
        if args[1].id == reference.id and args[2] == 1:
            project.run.pause_requested = True
        return result

    monkeypatch.setattr("app.application.ingestion.preprocessing.read_page", pause_after_page)

    async def compare_after_reading(current, client, store):
        assert all(d.read_complete for d in current.documents)
        assert len(client.calls) == 4
        client.calls.append(("bounded comparison", {}))
        current.results.append(
            Result(
                requirement_id=current.requirements[0].id,
                supplier_id=current.suppliers[0].id,
                status="fulfilled",
                rationale="Die gelesenen 28 Sekunden erfüllen die Testanforderung.",
                evidence=[
                    Evidence(document_id=offer.id, section_id="p1", quote=offer.sections[0].text)
                ],
                mode="copilot",
                model=current.run.model,
            )
        )
        store.save(current)
        return True

    # The evidence pipeline itself is exercised with full fixtures in test_evidence_pipeline.
    monkeypatch.setattr(
        "app.application.workflow.engine.run_evidence_pipeline", compare_after_reading
    )

    async def scenario():
        engine = Engine(ProjectStore(tmp_path))
        engine.start(project, StartRequest(mode="copilot", model="test-vision", consent=True))
        await engine.tasks[project.id]
        assert project.run.status == "paused" and len(fake.calls) == 2
        assert not project.results and len(reference.sections) == 2
        engine.start(project, StartRequest(mode="copilot", model="test-vision", consent=True))
        await engine.tasks[project.id]

    asyncio.run(scenario())
    assert project.run.status == "completed", project.run.error
    assert len(fake.calls) == 5
    assert all("attachments" in call[1] for call in fake.calls[:4])
    assert "attachments" not in fake.calls[4][1]
    assert all(d.read_complete for d in project.documents)
    assert len(project.results) == 1 and project.results[0].mode == "copilot"
    assert project.results[0].evidence[0].section_id == "p1"


def test_nonvision_model_stops_before_pdf_call(scan_pdf, tmp_path, monkeypatch):
    project = create_demo()
    project.documents[1] = read_document("R.pdf", scan_pdf, "reference", root=tmp_path)
    fake = FakeClient(vision=False)
    monkeypatch.setattr(model_provider(), "new_client", lambda: fake)

    async def scenario():
        engine = Engine(ProjectStore(tmp_path))
        engine.start(project, StartRequest(mode="copilot", model="test-vision", consent=True))
        await engine.tasks[project.id]

    asyncio.run(scenario())
    assert project.run.status == "failed" and "Bildverständnis" in project.run.error
    assert not fake.calls and not project.results


def test_provider_vision_value_error_is_sanitized(scan_pdf, tmp_path):
    class BrokenClient:
        async def create_session(self, **kwargs):
            raise ValueError("provider secret_token_should_never_be_persisted")

    document = read_document("S.pdf", scan_pdf, "reference", root=tmp_path)
    with pytest.raises(ValueError) as error:
        asyncio.run(read_page(BrokenClient(), document, 1, "test", tmp_path))
    assert "secret_token" not in str(error.value)
    assert not document.read_complete and not document.sections


def test_parallel_pages_keep_order_and_retry_only_failed_page(tmp_path, monkeypatch):
    from app.adapters.outbound.documents.pdf_assets import PageRenderError
    from app.application.ingestion.preprocessing import prepare_documents
    from app.domain.models import Section
    from app.domain.processing_issues import open_issues
    from tests.application.analysis.pipeline.test_evidence_pipeline import fixture_project

    async def scenario():
        project, store = fixture_project(), ProjectStore(tmp_path)
        document = project.documents[0]
        project.documents = [document]
        document.reader = "copilot_vision"
        document.read_complete = False
        document.sections = []
        document.page_count = 8
        project.run.text_concurrency = 1
        active = peak = 0
        calls, release = [], asyncio.Event()

        async def read(client, doc, page, *_args, **_kwargs):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            calls.append(page)
            if active == 4:
                release.set()
            await asyncio.wait_for(release.wait(), 2)
            if page == 1:
                await asyncio.sleep(0.02)
            active -= 1
            if page == 2 and calls.count(2) == 1:
                raise PageRenderError("Seite 2 überschreitet das Bildlimit.")
            return Section(id=f"p{page}", label=str(page), text="Text", page_number=page), []

        monkeypatch.setattr("app.application.ingestion.preprocessing.read_page", read)
        assert await prepare_documents(project, None, store)
        assert peak == 4 and sorted(calls) == list(range(1, 9))
        assert [s.page_number for s in document.sections] == [1, 3, 4, 5, 6, 7, 8]
        [issue] = open_issues(project)
        assert issue.unit_key == f"{document.id}:p2" and "Bildlimit" in issue.reason
        assert not document.read_complete
        store = ProjectStore(tmp_path)
        project = store.get(project.id)
        assert await prepare_documents(project, None, store)
        assert calls[8:] == [2] and not open_issues(project)
        assert project.documents[0].read_complete
        assert [s.page_number for s in project.documents[0].sections] == list(range(1, 9))

    asyncio.run(scenario())
