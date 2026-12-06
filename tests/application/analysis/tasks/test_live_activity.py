"""The live protocol shows each model call as it happens, without disturbing the run."""

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.tasks import live_activity
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner, isolated_json_call
from app.application.analysis.tasks.task_failures import TaskValidationError
from app.domain.evidence_models import CriteriaMappingResponse
from app.domain.models import Document, Project, Run, Supplier
from app.infrastructure.diagnostics.diagnostics import diagnostic_context, record


def event(name, **data):
    return SimpleNamespace(type=SimpleNamespace(value=name), data=SimpleNamespace(**data))


def project():
    return Project(
        name="Live",
        is_demo=False,
        documents=[
            Document(
                id="d1", name="Lastenheft.pdf", kind="reference", sections=[], sha256="x", size=1
            )
        ],
        requirements=[],
        suppliers=[Supplier(id="s1", name="Lieferant A", document_id="d2")],
        run=Run(status="running", model="sdk-fixture", output_tokens=4096, job_input_tokens=16000),
    )


class StreamingClient:
    def __init__(self, answer, drops=0):
        self.answer, self.drops, self.options = answer, drops, None

    async def create_session(self, **options):
        owner = self
        owner.options = options
        emit = options["on_event"]

        class Session:
            async def send_and_wait(self, *_args, **_kwargs):
                for _ in range(owner.drops):
                    emit(event("model.call_start"))
                    emit(event("model.call_failure", error_message="peer closed connection"))
                emit(event("model.call_start"))
                emit(event("assistant.reasoning_delta", delta_content="Ich prüfe "))
                emit(event("assistant.reasoning_delta", delta_content="die Gliederung."))
                emit(event("assistant.reasoning", content="Ich prüfe die Gliederung."))
                for part in (owner.answer[:10], owner.answer[10:]):
                    emit(event("assistant.message_delta", delta_content=part))
                emit(event("assistant.usage", input_tokens=1200, output_tokens=340))
                return SimpleNamespace(data=SimpleNamespace(content=owner.answer))

            async def abort(self):
                pass

            async def disconnect(self):
                pass

        return Session()


def test_model_call_shows_request_reasoning_drops_and_the_answer():
    item = project()
    answer = json.dumps({"complete": True, "groups": [{"topic": "Leistung"}]})
    client = StreamingClient(answer, drops=2)

    async def scenario():
        with live_activity.live_run(item), diagnostic_context(stage="document_structuring"):
            item.run.stage, item.run.current_document = "document_structuring", "d1"
            return await isolated_json_call(client, "m", "document_structuring", {}, "prompt", {})

    assert asyncio.run(scenario()) == answer
    assert client.options["streaming"] is True
    view = live_activity.snapshot(item.id)
    titles = [e["title"] for e in view["events"]]
    assert titles[:3] == [
        "Lauf gestartet",
        "Phase: Dokumente gliedern",
        "Anfrage an das Modell gesendet",
    ]
    assert titles.count("Verbindung zum Modell nach 0 s unterbrochen") == 2
    assert "Überlegung des Modells" in titles
    received = next(e for e in view["events"] if e["title"] == "Antwort erhalten")
    assert received["label"] == "Dokument gliedern"
    assert received["target"] == "Lastenheft.pdf"
    assert '"topic": "Leistung"' in received["text"]
    assert "340 Ausgabe-Token" in received["detail"]
    assert view["counters"] == {"calls": 1, "drops": 2, "answers": 1}
    assert view["calls"] == []
    assert view["finished_at"] is not None
    # Polling continues after the last seen event only.
    assert live_activity.snapshot(item.id, after=view["seq"])["events"] == []


def test_active_call_reports_streamed_progress_while_waiting():
    item = project()
    seen = []

    class Client(StreamingClient):
        async def create_session(self, **options):
            session = await super().create_session(**options)
            emit = options["on_event"]

            async def send_and_wait(*_args, **_kwargs):
                emit(event("model.call_start"))
                emit(event("assistant.message_delta", delta_content='{"complete": tr'))
                seen.append(live_activity.snapshot(item.id)["calls"])
                return SimpleNamespace(data=SimpleNamespace(content='{"complete": true}'))

            session.send_and_wait = send_and_wait
            return session

    async def scenario():
        with live_activity.live_run(item), diagnostic_context(stage="comparison"):
            await isolated_json_call(Client(""), "m", "criterion_scoring", {}, "p" * 3000, {})

    asyncio.run(scenario())
    (call,) = seen[0]
    assert call["label"] == "Kriterium bewerten"
    assert call["phase"] == "answering"
    assert call["answer_chars"] == len('{"complete": tr')
    assert call["answer_tail"] == '{"complete": tr'
    assert call["input"] == "4 KB"


def test_failed_call_and_pipeline_decisions_are_readable():
    item = project()

    class Failing(StreamingClient):
        async def create_session(self, **options):
            session = await super().create_session(**options)

            async def send_and_wait(*_args, **_kwargs):
                raise RuntimeError("Session error: Failed to get response from the model")

            session.send_and_wait = send_and_wait
            return session

    async def scenario():
        with live_activity.live_run(item):
            with pytest.raises(RuntimeError):
                await isolated_json_call(Failing(""), "m", "mapping", {}, "p", {})
            with diagnostic_context(kind="comparison_batch", job_id="j"):
                requirements = ["A-1", "A-2", "A-3", "A-4"]
                metadata = {"supplier_id": "s1", "requirement_ids": requirements}
                with live_activity.live_call("comparison_batch", metadata) as live:
                    live.answer("{}")
                record("job.error", error=TaskValidationError("Zitat nicht im Angebot gefunden."))
                record("job.completed")
            with diagnostic_context(stage="comparison"):
                record("pipeline.stage_started")
                record("pipeline.stage_started")
            item.run.status = "failed"
            item.run.error = "Verbindung unterbrochen."

    asyncio.run(scenario())
    events = live_activity.snapshot(item.id)["events"]
    by_title = {e["title"]: e for e in events}
    failed = by_title["Modellaufruf nach 0 s fehlgeschlagen"]
    assert failed["level"] == "error" and failed["label"] == "Kriterien zuordnen"
    rejected = by_title["Antwort abgelehnt"]
    assert rejected["label"] == "Anforderungspaket vergleichen"
    assert rejected["target"] == "Lieferant A · A-1, A-2, A-3 und 1 weitere"
    assert rejected["detail"].startswith("Zitat nicht im Angebot gefunden.")
    assert by_title["Antwort geprüft und übernommen"]["level"] == "success"
    assert [e["title"] for e in events].count("Phase: Angebote vergleichen") == 1
    # The run status is read when the run scope ends.
    assert (events[-1]["title"], events[-1]["detail"]) == (
        "Lauf abgebrochen",
        "Verbindung unterbrochen.",
    )


def test_live_view_is_inactive_outside_a_run_and_never_breaks_the_pipeline(tmp_path):
    item = project()
    assert not live_activity.active()
    record("job.completed")  # no feed: nothing happens
    assert live_activity.snapshot("unknown")["events"] == []

    class Model:
        async def run_structured_task(self, *_):
            return json.dumps({"complete": True, "rows": []})

    async def scenario():
        with live_activity.live_run(item):
            feed = live_activity._current.get()
            feed.add = None  # a broken live view must not affect the analysis
            return await StructuredTaskRunner(item, Model(), ProjectStore(tmp_path)).run(
                "mapping", "Test", {}, CriteriaMappingResponse
            )

    result, _ = asyncio.run(scenario())
    assert result.complete


def test_long_answers_are_clipped_for_display_only():
    item = project()
    answer = "x" * (live_activity.TEXT_LIMIT + 500)

    async def scenario():
        with live_activity.live_run(item):
            return await isolated_json_call(StreamingClient(answer), "m", "mapping", {}, "p", {})

    assert asyncio.run(scenario()) == answer
    received = next(
        e for e in live_activity.snapshot(item.id)["events"] if e["title"] == "Antwort erhalten"
    )
    assert received["text_length"] == len(answer)
    assert received["text"].endswith(" …")
    assert len(received["text"]) <= live_activity.TEXT_LIMIT + 2


def test_transport_status_and_events_reach_the_live_view(monkeypatch):
    item = project()
    seen = []

    def status(client):
        seen.append(client)
        return {"in_use": "websocket", "open_websockets": 1, "last_pong_age_seconds": 3.0}

    monkeypatch.setitem(
        sys.modules,
        "app.adapters.outbound.copilot.model_transport",
        SimpleNamespace(current_transport_status=status),
    )
    client = object()
    with live_activity.live_run(item):
        live_activity.attach_client(client)
        record("transport.websocket_opened", ping_interval_seconds=10)
        record("transport.websocket_opened", ping_interval_seconds=10, bridged=True)
        record("transport.websocket_failed", reason="proxy_rejected_upgrade")
        record("transport.fallback_http", reason="proxy_rejected_upgrade")
        record("transport.websocket_closed", abnormal=False)
        view = live_activity.snapshot(item.id)
    assert view["transport"]["in_use"] == "websocket"
    assert seen == [client]
    titles = [(e["title"], e.get("detail")) for e in view["events"]]
    assert titles.count(("Modellaufrufe laufen über WebSocket", "Keepalive-Ping alle 10 s")) == 1
    assert ("WebSocket-Verbindung nicht möglich", "proxy_rejected_upgrade") in titles
    assert ("Modellverbindung läuft ab jetzt über HTTP", "proxy_rejected_upgrade") in titles
    assert not any(t == "WebSocket-Verbindung unerwartet getrennt" for t, _ in titles)
    # After the run the client is gone; no stale transport line.
    assert live_activity.snapshot(item.id)["transport"] is None


def test_immediate_structuring_retry_is_announced():
    item = project()
    with live_activity.live_run(item):
        record("document_structure.retry_missing_plans", document_count=1)
    events = live_activity.snapshot(item.id)["events"]
    assert ("Gliederung wird sofort erneut versucht", "1 Dokument ist noch nicht gegliedert.") in [
        (e["title"], e.get("detail")) for e in events
    ]


def test_live_view_never_shows_raw_provider_error_text():
    item = project()
    secret = "Bearer ghu_SECRET_TOKEN_VALUE"

    class Failing(StreamingClient):
        async def create_session(self, **options):
            session = await super().create_session(**options)
            emit = options["on_event"]

            async def send_and_wait(*_args, **_kwargs):
                emit(event("model.call_start"))
                emit(
                    event(
                        "model.call_failure",
                        error_message=f"Authorization: {secret}; peer closed connection "
                        "without sending TLS close_notify",
                    )
                )
                raise RuntimeError(f"HTTP 401 unauthorized; Authorization: {secret}")

            session.send_and_wait = send_and_wait
            return session

    async def scenario():
        with live_activity.live_run(item):
            with pytest.raises(RuntimeError):
                await isolated_json_call(Failing(""), "m", "mapping", {}, "p", {})
            with diagnostic_context(kind="comparison_batch", job_id="j"):
                record("job.error", error=RuntimeError(f"socket hang up; token={secret}"))

    asyncio.run(scenario())
    view = json.dumps(live_activity.snapshot(item.id), ensure_ascii=False)
    assert "SECRET" not in view and "ghu_" not in view
    assert "peer closed connection without sending TLS close_notify" in view


def test_finished_feeds_release_the_client_and_retention_is_bounded():
    first = project()
    with live_activity.live_run(first):
        live_activity.attach_client(object())
    assert live_activity._feeds[first.id].client is None
    for _ in range(live_activity.MAX_FEEDS):
        with live_activity.live_run(project()):
            pass
    assert first.id not in live_activity._feeds
    assert len(live_activity._feeds) <= live_activity.MAX_FEEDS
