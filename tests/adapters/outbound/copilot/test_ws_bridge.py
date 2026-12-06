"""MAE carries the runtime's HTTP Responses requests over WebSocket with keepalive pings."""

import asyncio
import json
import os

import httpx
import pytest
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

from app.adapters.outbound.copilot import model_transport
from app.adapters.outbound.copilot.model_transport import ModelTransport, current_transport_status
from app.application.analysis.tasks.structured_tasks import provider_failure_reason
from tests.adapters.outbound.copilot.test_model_transport import client_for, port, request_context

TOKEN = "PRIVATE_BRIDGE_TOKEN"


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("MAE_DIAGNOSTICS_RESOURCES", "0")


def responses_request(url, **body):
    payload = {"model": "gpt-6-luna", "stream": True, "input": "Hallo", **body}
    return httpx.Request(
        "POST",
        url,
        json=payload,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Copilot-Integration-Id": "copilot-developer-cli",
            "Accept": "text/event-stream",
        },
    )


def sse_events(text):
    return [
        json.loads(line[len("data: ") :]) for line in text.splitlines() if line.startswith("data: ")
    ]


class Upstream:
    """A local stand-in for wss://…/responses, as the user's probe used it."""

    def __init__(self, *, silence=0.0, drop_after=None, first_error=False, reject=False):
        self.silence, self.drop_after = silence, drop_after
        self.first_error, self.reject = first_error, reject
        self.messages, self.headers, self.pings = [], [], 0

    def process_request(self, connection, request):
        self.headers.append({k.lower(): v for k, v in request.headers.raw_items()})
        if self.reject:
            return Response(403, "Forbidden", request.headers.__class__(), b"denied")
        return None

    async def handler(self, websocket):
        message = json.loads(await websocket.recv())
        self.messages.append(message)
        if self.first_error:
            await websocket.send(json.dumps({"type": "error", "error": {"message": "bad"}}))
            return
        await websocket.send(json.dumps({"type": "response.created", "response": {"id": "r1"}}))
        await asyncio.sleep(self.silence)  # silent reasoning: only pings keep the line busy
        if self.drop_after == "created":
            await websocket.close(code=1011)
            return
        await websocket.send(json.dumps({"type": "response.output_text.delta", "delta": "Ja"}))
        await websocket.send(
            json.dumps({"type": "response.completed", "response": {"id": "r1", "status": "done"}})
        )
        try:
            await websocket.recv()
        except ConnectionClosed:
            pass

    def server(self):
        return serve(
            self.handler,
            "127.0.0.1",
            0,
            process_request=self.process_request,
            ping_interval=None,
        )


async def send(handler, request, session="session"):
    response = await handler.send_request(request, request_context(str(request.url), session))
    text = (await response.aread()).decode()
    await response.aclose()
    return response, text


def test_silent_answer_arrives_over_websocket_with_pings_and_as_sse():
    upstream = Upstream(silence=1.2)

    async def scenario():
        async with upstream.server() as server:
            handler = ModelTransport("auto", ping_interval=0.2, ping_timeout=2)
            url = f"http://127.0.0.1:{port(server)}/responses"
            response, text = await send(handler, responses_request(url))
            report = handler.report()
            await handler.aclose()
            return response, text, report

    response, text, report = asyncio.run(scenario())
    assert response.headers["content-type"] == "text/event-stream"
    assert [e["type"] for e in sse_events(text)] == [
        "response.created",
        "response.output_text.delta",
        "response.completed",
    ]
    assert "event: response.completed\n" in text
    [message] = upstream.messages
    assert message["type"] == "response.create" and message["model"] == "gpt-6-luna"
    assert "stream" not in message and message["input"] == "Hallo"
    [headers] = upstream.headers
    assert headers["authorization"] == f"Bearer {TOKEN}"
    assert headers["copilot-integration-id"] == "copilot-developer-cli"
    assert "accept" not in headers and "content-type" not in headers
    ws, http = report["websocket"], report["http"]
    assert ws["bridged_requests"] == 1 and ws["responses_completed"] == 1
    assert ws["pings_sent"] >= ws["pongs_received"] >= 3
    assert report["keepalive_confirmed"] and report["verdict"] == "websocket_used"
    assert http["model_requests"] == 0
    assert TOKEN not in json.dumps(report)


def test_refused_upgrade_sends_this_and_later_requests_over_http(monkeypatch):
    upstream = Upstream(reject=True)
    sent = []

    class Pool:
        def __init__(self, **_kwargs):
            pass

        async def handle_async_request(self, request):
            sent.append(json.loads(await request.aread()))
            body = b'event: response.completed\ndata: {"type":"response.completed"}\n\n'
            return httpx.Response(200, stream=httpx.ByteStream(body))

        async def aclose(self):
            pass

    async def scenario():
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", Pool)
        async with upstream.server() as server:
            handler = ModelTransport("auto")
            # As in a run: the session was created with MAE's session ID for this model.
            session = handler.session_options("gpt-6-luna")["session_id"]
            url = f"http://127.0.0.1:{port(server)}/responses"
            for _ in range(2):
                await send(handler, responses_request(url), session)
            report, status = handler.report(), current_transport_status(client_for(handler))
            await handler.aclose()
            return report, status

    report, status = asyncio.run(scenario())
    # The original request reaches HTTP unchanged, including "stream".
    assert sent == [{"model": "gpt-6-luna", "stream": True, "input": "Hallo"}] * 2
    assert len(upstream.headers) == 1  # no second upgrade attempt after the fallback
    assert report["websocket"]["failure_reasons"] == {"upgrade_rejected": 1}
    assert report["verdict"] == "websocket_failed_fell_back_to_http"
    assert status["fallback_reason"] == "upgrade_rejected"


def test_error_as_first_event_falls_back_before_anything_reaches_the_runtime(monkeypatch):
    upstream = Upstream(first_error=True)

    class Pool:
        def __init__(self, **_kwargs):
            pass

        async def handle_async_request(self, request):
            return httpx.Response(200, stream=httpx.ByteStream(b"data: {}\n\n"))

        async def aclose(self):
            pass

    async def scenario():
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", Pool)
        async with upstream.server() as server:
            handler = ModelTransport("auto")
            url = f"http://127.0.0.1:{port(server)}/responses"
            _, text = await send(handler, responses_request(url))
            report = handler.report()
            await handler.aclose()
            return text, report

    text, report = asyncio.run(scenario())
    assert text == "data: {}\n\n"
    assert report["websocket"]["failure_reasons"] == {"error_event": 1}


def test_drop_mid_answer_is_a_recoverable_transport_interruption():
    upstream = Upstream(drop_after="created")

    async def scenario():
        async with upstream.server() as server:
            handler = ModelTransport("auto")
            url = f"http://127.0.0.1:{port(server)}/responses"
            request = responses_request(url)
            response = await handler.send_request(request, request_context(url))
            with pytest.raises(ConnectionError) as dropped:
                await response.aread()
            await response.aclose()
            await handler.aclose()
            return dropped.value

    error = asyncio.run(scenario())
    wrapped = Exception(
        "Failed to get response from the AI model; retried 5 times (total retry wait time: "
        f"5 seconds) Last error: Failed model HTTP request: {error}"
    )
    assert provider_failure_reason(wrapped) == "transport_interrupted"


def test_http_mode_large_and_non_streaming_requests_stay_on_http(monkeypatch):
    attempts = []

    async def bridge_attempt(*_args, **_kwargs):
        attempts.append(1)
        raise AssertionError("no WebSocket expected")

    class Pool:
        def __init__(self, **_kwargs):
            pass

        async def handle_async_request(self, request):
            return httpx.Response(200, stream=httpx.ByteStream(b"data: {}\n\n"))

        async def aclose(self):
            pass

    async def scenario():
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", Pool)
        monkeypatch.setattr(model_transport, "_NoRedirectConnect", bridge_attempt)
        url = "http://127.0.0.1:9/responses"
        forced = ModelTransport("http")
        await send(forced, responses_request(url))
        auto = ModelTransport("auto")
        big = "x" * (model_transport.WS_BRIDGE_MAX_BYTES + 1)
        await send(auto, responses_request(url, input=big))
        await send(auto, responses_request(url, stream=False))
        reasons = auto.report()["http"]["selection_reasons"]
        await forced.aclose()
        await auto.aclose()
        return reasons

    reasons = asyncio.run(scenario())
    assert not attempts
    assert reasons == {"request_too_large_for_websocket": 1, "non_streaming_request": 1}
