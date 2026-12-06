"""Bridge review findings: cancellation, no replay, rate limits, malformed events, redirects."""

import asyncio
import json

import httpx
import pytest
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

from app.adapters.outbound.copilot import model_transport
from app.adapters.outbound.copilot.model_transport import ModelTransport
from app.infrastructure.diagnostics.diagnostic_transport import (
    empty_transport,
    summarize_transports,
)
from tests.adapters.outbound.copilot.test_model_transport import port, request_context
from tests.adapters.outbound.copilot.test_ws_bridge import (  # noqa: F401
    Upstream,
    local_only,
    responses_request,
    send,
    sse_events,
)


class Silent(Upstream):
    """Reads response.create, then neither answers nor closes, or closes at once."""

    def __init__(self, *, close=False):
        super().__init__()
        self.close, self.received, self.closed = close, asyncio.Event(), False

    async def handler(self, websocket):
        self.messages.append(json.loads(await websocket.recv()))
        self.received.set()
        if self.close:
            await websocket.close()
            return
        try:
            await websocket.recv()
        except ConnectionClosed:
            self.closed = True


def http_pool(sent):
    class Pool:
        def __init__(self, **_kwargs):
            pass

        async def handle_async_request(self, request):
            sent.append(json.loads(await request.aread()))
            return httpx.Response(200, stream=httpx.ByteStream(b"data: {}\n\n"))

        async def aclose(self):
            pass

    return Pool


def test_cancel_before_the_first_event_closes_the_socket():
    upstream = Silent()

    async def scenario():
        async with upstream.server() as server:
            handler = ModelTransport("auto", ping_interval=0.1, ping_timeout=2)
            url = f"http://127.0.0.1:{port(server)}/responses"
            task = asyncio.create_task(
                handler.send_request(responses_request(url), request_context(url))
            )
            await asyncio.wait_for(upstream.received.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            for _ in range(100):
                if upstream.closed:
                    break
                await asyncio.sleep(0.02)
            sockets = len(handler.sockets)
            await handler.aclose()
            return sockets

    assert asyncio.run(scenario()) == 0
    assert upstream.closed and upstream.messages


def test_close_after_sending_never_replays_the_same_request(monkeypatch):
    upstream = Silent(close=True)
    sent = []

    async def scenario():
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", http_pool(sent))
        async with upstream.server() as server:
            handler = ModelTransport("auto")
            url = f"http://127.0.0.1:{port(server)}/responses"
            with pytest.raises(ConnectionError) as dropped:
                await handler.send_request(responses_request(url), request_context(url))
            # The runtime's retry of this dropped stream goes over HTTP.
            await send(handler, responses_request(url))
            report = handler.report()
            await handler.aclose()
            return dropped.value, report

    error, report = asyncio.run(scenario())
    assert len(upstream.messages) == 1 and len(sent) == 1
    assert "stream disconnected" in str(error)
    assert report["websocket"]["failure_reasons"] == {"closed_before_first_frame": 1}
    assert report["websocket"]["closed_abnormally"] == 1


def test_rate_limit_error_is_passed_through_without_disabling_websocket():
    class Throttled(Upstream):
        async def handler(self, websocket):
            self.messages.append(json.loads(await websocket.recv()))
            await websocket.send(
                json.dumps({"type": "error", "status": 429, "error": {"code": "rate_limited"}})
            )

    upstream = Throttled()

    async def scenario():
        async with upstream.server() as server:
            handler = ModelTransport("auto")
            url = f"http://127.0.0.1:{port(server)}/responses"
            _, text = await send(handler, responses_request(url))
            report = handler.report()
            await handler.aclose()
            return text, report

    text, report = asyncio.run(scenario())
    assert sse_events(text)[0]["status"] == 429
    assert report["fallback_reason"] is None and not report["websocket"]["failed"]


def test_malformed_event_mid_answer_is_a_content_free_transport_error():
    class Garbled(Upstream):
        async def handler(self, websocket):
            await websocket.recv()
            await websocket.send(json.dumps({"type": "response.created"}))
            await websocket.send("{not json PRIVATE")
            try:
                await websocket.recv()
            except ConnectionClosed:
                pass

    async def scenario():
        async with Garbled().server() as server:
            handler = ModelTransport("auto")
            url = f"http://127.0.0.1:{port(server)}/responses"
            response = await handler.send_request(responses_request(url), request_context(url))
            with pytest.raises(ConnectionError) as broken:
                await response.aread()
            await response.aclose()
            report = handler.report()
            await handler.aclose()
            return broken.value, report

    error, report = asyncio.run(scenario())
    assert "PRIVATE" not in str(error) and "stream disconnected" in str(error)
    assert report["websocket"]["closed_abnormally"] == 1


def test_cross_origin_redirect_is_not_followed(monkeypatch):
    sent = []
    target = Upstream()

    class Redirecting(Upstream):
        location = None

        def process_request(self, connection, request):
            self.headers.append(dict(request.headers.raw_items()))
            headers = request.headers.__class__()
            headers["Location"] = self.location
            return Response(302, "Found", headers, b"")

    source = Redirecting()

    async def scenario():
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", http_pool(sent))
        async with target.server() as other:
            source.location = f"ws://localhost:{port(other)}/responses"
            async with source.server() as server:
                handler = ModelTransport("auto")
                url = f"http://127.0.0.1:{port(server)}/responses"
                await send(handler, responses_request(url))
                report = handler.report()
                await handler.aclose()
                return report

    report = asyncio.run(scenario())
    assert source.headers and not target.headers and not target.messages
    assert len(sent) == 1  # the request went over HTTP to the original URL instead
    assert report["websocket"]["failed"] == 1


def test_streaming_flag_and_continuations_decide_eligibility(monkeypatch):
    sent = []

    async def no_websocket(*_args, **_kwargs):
        raise AssertionError("no WebSocket expected")

    async def scenario():
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", http_pool(sent))
        monkeypatch.setattr(model_transport, "_NoRedirectConnect", no_websocket)
        handler = ModelTransport("auto")
        url = "http://127.0.0.1:9/responses"
        await send(handler, httpx.Request("POST", url, json={"model": "m", "input": "x"}))
        await send(handler, responses_request(url, previous_response_id="resp_1"))
        handler.remember_endpoints("plain-model", ["/responses"])
        session = handler.session_options("plain-model")["session_id"]
        await send(handler, responses_request(url), session)
        reasons = handler.report()["http"]["selection_reasons"]
        await handler.aclose()
        return reasons

    assert asyncio.run(scenario()) == {
        "non_streaming_request": 1,
        "continuation_request": 1,
        "not_offered": 1,
    }
    assert len(sent) == 3


def test_older_transport_snapshots_without_bridge_counters_still_summarize():
    old = empty_transport("auto")
    del old["websocket"]["bridged_requests"]
    assert summarize_transports([old])["websocket"]["bridged_requests"] == 0
