import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import ClassVar
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.adapters.inbound.api import connection, downloads
from app.adapters.outbound.copilot import connection_test as probe
from app.infrastructure.diagnostics import diagnostics

OPTIONS = {"reasoning_effort": "high", "context_tier": "default"}
SECRET = "CREDENTIAL_MUST_STAY_PRIVATE"
DOCUMENT = "VERTRAULICHE_ANGEBOTSDATEN"
ANSWER = '{"cost": 43210}'


class Simulation:
    def __init__(self, monkeypatch):
        self.time = 0
        self.service = probe.ConnectionTest(lambda: self.time)
        self.modes = []
        self.prompts = []
        self.stopped = []
        self.responses = {}
        self.gate = None
        self.waiting = asyncio.Event()
        monkeypatch.setenv("COPILOT_GITHUB_TOKEN", SECRET)
        monkeypatch.setenv("MAE_DIAGNOSTICS_RESOURCES", "0")
        monkeypatch.setattr(connection, "connection_test", self.service)
        monkeypatch.setattr(probe, "new_client", self.client)
        monkeypatch.setattr(probe, "transport_report", lambda c: c.report)

        async def start(client):
            self.time += 11  # Auth, catalogue and startup must not be counted as radio silence.

        async def stop(client):
            self.stopped.append(client.mode)
            self.time += 12

        async def models(client):
            return {
                "auto": SimpleNamespace(
                    id="auto", name="Auto", supported_reasoning_efforts=["high"]
                )
            }

        monkeypatch.setattr(probe, "start_client", start)
        monkeypatch.setattr(probe, "stop_client", stop)
        monkeypatch.setattr(probe, "available_models", models)

    def client(self, *, transport):
        self.modes.append(transport)
        simulation = self
        scenario = self.responses.get(transport, "held")
        ws = transport == "websocket"
        blocked = scenario in ("blocked", "fallback")
        http_requests = int(not ws or scenario == "fallback")
        if scenario in ("dropped", "heartbeat_retry") and not ws:
            http_requests = 2
        completed_gap = 5 if scenario == "heartbeat_retry" else 55
        if ws or scenario in ("dropped", "unauthorized"):
            completed_gap = None

        class Client:
            mode = transport
            report: ClassVar[dict] = {
                "mode": transport,
                "model_advertises_websocket": True,
                "keepalive_confirmed": ws and not blocked,
                "websocket": {
                    "attempts": int(ws),
                    "opened": int(ws and not blocked),
                    "failed": int(blocked),
                    "failure_reasons": {"proxy_rejected": 1} if blocked else {},
                    "pings_sent": int(ws and not blocked) * 4,
                    "pongs_received": int(ws and not blocked) * 4,
                    "max_seconds_without_frames": 12 if ws else None,
                    "closed_abnormally": False,
                },
                "http": {
                    "requests": http_requests,
                    "model_requests": http_requests,
                    "failures": int(scenario in ("dropped", "unauthorized", "heartbeat_retry")),
                    "max_seconds_without_frames": 44 if scenario == "heartbeat_retry" else 55,
                    "completed_model_request_max_gap_seconds": completed_gap,
                },
                "fallback_to_http": scenario == "fallback",
                "fallback_reason": "proxy_rejected" if blocked else None,
                "verdict": "websocket_blocked" if blocked else transport,
            }

            async def get_auth_status(self):
                # The runtime's login status can read "unauthenticated" for a
                # working token; the test must try the token, not ask this.
                raise AssertionError("auth.getStatus must not gate the connection test")

            async def create_session(self, **config):
                assert config["model"] == "auto" and config["context_tier"] == "default"
                assert config["reasoning_effort"] == "high" and config["available_tools"] == []

                def emit(seconds, event, **data):
                    simulation.time += seconds
                    config["on_event"](SimpleNamespace(type=event, data=SimpleNamespace(**data)))

                class Session:
                    async def send_and_wait(self, prompt, *, timeout):
                        simulation.prompts.append(prompt)
                        emit(1, "session.start")
                        emit(2, "model.call_start")
                        if scenario == "blocked":
                            raise ConnectionRefusedError(SECRET)
                        if scenario == "unauthorized":
                            emit(
                                3,
                                "model.call_failure",
                                failure_kind="api",
                                error_message="HTTP 401",
                            )
                            raise RuntimeError("HTTP 401 " + SECRET)
                        if scenario in ("dropped", "recovered", "heartbeat_retry"):
                            emit(
                                44 if scenario == "heartbeat_retry" else 35,
                                "model.call_failure",
                                failure_kind="transport",
                                error_message="peer closed connection " + SECRET,
                            )
                            if simulation.gate:
                                simulation.waiting.set()
                                await simulation.gate.wait()
                            emit(70, "model.call_start")  # SDK retry delay is not silence.
                            if scenario == "dropped":
                                emit(
                                    34,
                                    "model.call_failure",
                                    failure_kind="transport",
                                    duration=timedelta(seconds=34),
                                )
                                raise ConnectionResetError("peer closed connection " + SECRET)
                        if scenario == "streamed":
                            for _ in range(7):
                                emit(18, "assistant.reasoning_delta", delta_content=DOCUMENT)
                        wait = 18 if scenario in ("streamed", "recovered") else 55
                        if scenario == "finished_first":
                            emit(wait, "model.call_finished", outcome="success")
                            emit(9, "assistant.message", content=ANSWER)
                        else:
                            emit(wait, "assistant.message", content=ANSWER)
                            emit(0, "model.call_finished", outcome="success")
                        return SimpleNamespace(data=SimpleNamespace(content=ANSWER))

                    async def abort(self):
                        pass

                    async def disconnect(self):
                        simulation.time += 10

                return Session()

        return Client()

    async def run(self, path, **responses):
        self.responses.update(responses)
        project_id = str(uuid4())
        assert self.service.start(path, project_id, "auto", OPTIONS)
        await self.service.task
        assert self.modes == self.stopped == ["http", "websocket"]
        assert len(self.prompts) == 2 and self.prompts[0] != self.prompts[1]
        return self.service.snapshot(), diagnostics.export_diagnostics(path, project_id)


@pytest.fixture
def sim(monkeypatch):
    return Simulation(monkeypatch)


def test_http_drops_websocket_survives_and_exports_only_measurements(tmp_path, sim):
    state, export = asyncio.run(sim.run(tmp_path, http="dropped"))
    assert state["phase"] == "completed"
    http, ws = state["results"].values()
    assert http["drop_silences_seconds"] == [35, 34]
    assert http["provider_failure_reason"] == "transport_interrupted"
    assert http["longest_silence_seconds"] == 35 and http["first_content_seconds"] is None
    assert ws["success"] and ws["delivered_silence_seconds"] == 55
    assert ws["first_sdk_event_seconds"] == 1 and ws["first_content_seconds"] == 58
    assert "getrennt" in state["verdict"] and "WebSocket mit Ping hielt 55 s" in state["verdict"]
    events = export["runs"][0]["events"]
    assert events[0]["stage"] == "connection_test"
    assert [e["result"] for e in events if e["event"] == "connection_test.transport_result"] == [
        http,
        ws,
    ]
    assert [e["verdict"] for e in events if e["event"] == "connection_test.verdict"] == [
        state["verdict"]
    ]
    encoded = json.dumps([state, export])
    for forbidden in (SECRET, DOCUMENT, ANSWER, "Synthetic connection test"):
        assert forbidden not in encoded
    assert all(DOCUMENT not in p and SECRET not in p for p in sim.prompts)


def test_both_survive(tmp_path, sim):
    state, _ = asyncio.run(sim.run(tmp_path))
    for result in state["results"].values():
        assert result["success"] and result["total_seconds"] >= 55
        assert result["drop_silences_seconds"] == [] and result["longest_silence_seconds"] == 55
    assert (
        "HTTP hielt 55 s" in state["verdict"]
        and "WebSocket mit Ping hielt 55 s" in state["verdict"]
    )


def test_api_rejection_keeps_failure_category_without_counting_a_drop(tmp_path, sim):
    state, _ = asyncio.run(sim.run(tmp_path, http="unauthorized"))
    http = state["results"]["http"]
    assert not http["success"]
    assert http["drops"] == 0 and http["drop_silences_seconds"] == []
    assert http["provider_failure_reason"] == "auth"
    assert http["call_failures_by_kind"] == {"api": 1}
    assert http["verdict"] == "HTTP: Anmeldung abgelehnt."


def test_http_retry_uses_only_the_wire_gap_of_the_delivered_response(tmp_path, sim):
    state, _ = asyncio.run(sim.run(tmp_path, http="heartbeat_retry"))
    http = state["results"]["http"]
    assert http["drops"] == 1 and http["drop_silences_seconds"] == [44]
    assert http["success"] and http["delivered_silence_seconds"] == 55
    assert http["transport_report"]["http"]["completed_model_request_max_gap_seconds"] == 5
    assert (
        http["verdict"]
        == "HTTP ist nicht aussagekräftig. Längste Funkstille im erfolgreichen Versuch 5.0 s."
    )


@pytest.mark.parametrize("scenario", ["blocked", "fallback"])
def test_blocked_websocket_even_if_http_fallback_answers(tmp_path, sim, scenario):
    state, _ = asyncio.run(sim.run(tmp_path, http="dropped", websocket=scenario))
    ws = state["results"]["websocket"]
    assert ws["success"] is (scenario == "fallback")
    assert "WebSocket-Verbindungsaufbau blockiert" in state["verdict"]
    assert "Proxy hat den Aufbau abgelehnt" in ws["verdict"] and "hielt" not in ws["verdict"]
    assert ws["transport_report"]["websocket"]["failure_reasons"] == {"proxy_rejected": 1}


def test_streaming_and_retry_backoff_do_not_prove_long_silence(tmp_path, sim):
    state, export = asyncio.run(sim.run(tmp_path, http="streamed", websocket="recovered"))
    assert state["results"]["http"]["first_content_seconds"] == 147
    assert state["results"]["http"]["longest_silence_seconds"] == 18
    assert state["results"]["websocket"]["drop_silences_seconds"] == [35]
    assert state["results"]["websocket"]["delivered_silence_seconds"] == 18
    assert all("nicht aussagekräftig" in r["verdict"] for r in state["results"].values())
    assert DOCUMENT not in json.dumps(export)


def test_sdk_completion_order_and_http_heartbeat(tmp_path, sim, monkeypatch):
    def report(client):
        observed = client.report
        if client.mode == "http":
            observed["http"]["completed_model_request_max_gap_seconds"] = 17
        observed.update(fallback_reason=SECRET, debug=DOCUMENT)
        observed["websocket"]["failure_reasons"][SECRET] = 1
        return observed

    monkeypatch.setattr(probe, "transport_report", report)
    state, export = asyncio.run(sim.run(tmp_path, http="finished_first"))
    assert state["results"]["http"]["longest_silence_seconds"] == 55
    assert "nicht aussagekräftig" in state["results"]["http"]["verdict"]
    assert "17" in state["results"]["http"]["verdict"]
    assert SECRET not in json.dumps([state, export]) and DOCUMENT not in json.dumps([state, export])


def test_invalid_options_prevent_model_calls_and_shutdown_cleans_active_client(tmp_path, sim):
    async def exercise():
        project_id = str(uuid4())
        sim.service.start(tmp_path, project_id, "auto", {**OPTIONS, "context_tier": "invalid"})
        await sim.service.task
        assert not sim.prompts
        assert all(
            r.provider_failure_reason == "options_unavailable" for r in sim.service.results.values()
        )
        sim.responses["http"] = "dropped"
        sim.gate = asyncio.Event()
        sim.service.start(tmp_path, project_id, "auto", OPTIONS)
        await asyncio.wait_for(sim.waiting.wait(), 3)
        await sim.service.shutdown()
        assert sim.service.phase == "failed" and sim.service.current is None
        assert sim.modes == sim.stopped == ["http", "websocket", "http"]

    asyncio.run(exercise())


def test_routes_admit_one_task_poll_and_attach_to_project_export(sim, tmp_path, monkeypatch):
    project = SimpleNamespace(id=str(uuid4()), run=SimpleNamespace(analysis_mode="targeted"))
    store = SimpleNamespace(directory=tmp_path, get=lambda _: project, latest=lambda: project)
    app = FastAPI()
    app.state.store = store
    app.state.engine = SimpleNamespace(tasks={})
    app.include_router(connection.router)
    app.include_router(downloads.router)
    endpoint = "/api/copilot/connection-test"

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as api:
            assert (await api.get(endpoint)).json()["phase"] == "idle"
            monkeypatch.delenv("COPILOT_GITHUB_TOKEN")
            assert (await api.post(endpoint)).status_code == 409
            monkeypatch.setenv("COPILOT_GITHUB_TOKEN", SECRET)
            app.state.engine.tasks["analysis"] = asyncio.current_task()
            assert (await api.post(endpoint)).status_code == 409
            app.state.engine.tasks.clear()
            body = {"project_id": project.id, "model": "auto", "options": OPTIONS}
            sim.responses["http"] = "dropped"
            sim.gate = asyncio.Event()
            started, other = await asyncio.gather(
                api.post(endpoint, json=body), api.post(endpoint, json=body)
            )
            assert sorted([started.status_code, other.status_code]) == [202, 409]
            await asyncio.wait_for(sim.waiting.wait(), 3)
            response = (await api.get(endpoint)).json()
            assert response["current_transport"] == "http" and response["elapsed_seconds"] == 49
            assert response["results"]["http"]["total_seconds"] == 49
            assert response["results"]["http"]["drops"] == 1
            assert response["results"]["http"]["drop_silences_seconds"] == [35]
            sim.gate.set()
            await sim.service.task
            assert (await api.get(endpoint)).json()["phase"] == "completed"
            report = (await api.get(f"/api/projects/{project.id}/diagnostics")).json()
            assert len(report["runs"]) == 1 and report["project_id"] == project.id
            assert sim.modes == ["http", "websocket"]
            defaults = {
                "model": "auto",
                "modelOptions": OPTIONS,
                "readerModel": "",
                "readerOptions": OPTIONS,
                "mappingModel": "",
                "mappingOptions": OPTIONS,
                "analysisMode": "targeted",
                "textConcurrency": 1,
            }
            assert (await api.put("/api/copilot/start-defaults", json=defaults)).is_success
            assert (await api.post(endpoint)).status_code == 202
            await sim.service.task
            assert sim.service.results["websocket"].success

    asyncio.run(exercise())
