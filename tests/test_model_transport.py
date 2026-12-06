"""Offline transport acceptance through the installed SDK adapter and loopback servers."""

import asyncio
import base64
import contextvars
import json
import logging
import os
import ssl
import threading
import time
import urllib.request
from http import HTTPStatus
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from copilot.copilot_request_handler import CopilotRequestContext, create_copilot_request_adapter
from copilot.generated.rpc import (
    LlmInferenceHTTPRequestChunkRequest,
    LlmInferenceHTTPRequestStartRequest,
    LlmInferenceHTTPRequestStartTransport,
)
from websockets.asyncio.server import serve

from app.adapters.outbound.copilot import copilot_adapter, model_transport
from app.adapters.outbound.copilot.model_transport import (
    ModelTransport,
    current_transport_status,
    transport_report,
)
from app.application.analysis.tasks.structured_tasks import provider_failure_reason
from app.infrastructure.diagnostics import diagnostics
from app.infrastructure.diagnostics.diagnostic_transport import (
    empty_transport,
    summarize_transports,
)

TOKEN = "PRIVATE_FIXTURE_TOKEN"


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("MAE_DIAGNOSTICS_RESOURCES", "0")


def client_for(handler):
    return SimpleNamespace(_mae_model_transport=handler)


def request_context(url, session="session"):
    return CopilotRequestContext(
        request_id=str(uuid4()),
        session_id=session,
        transport="http",
        url=url,
        headers={},
        cancel_event=asyncio.Event(),
    )


def port(server):
    return server.sockets[0].getsockname()[1]


class RuntimeBridge:
    """Drive the SDK's public inference RPC adapter. No native process or provider."""

    def __init__(self, handler):
        self.adapter = create_copilot_request_adapter(handler, lambda: self)
        self.head = asyncio.Queue()
        self.frames = asyncio.Queue()
        self.request_id = str(uuid4())

    async def http_response_start(self, head):
        await self.head.put(head)

    async def http_response_chunk(self, frame):
        await self.frames.put(frame)

    async def start(self, url, *, transport="websocket", method="GET", session="session"):
        await self.adapter.http_request_start(
            LlmInferenceHTTPRequestStartRequest(
                method=method,
                url=url,
                request_id=self.request_id,
                session_id=session,
                headers={"Authorization": ["Bearer " + TOKEN]},
                transport=LlmInferenceHTTPRequestStartTransport(transport),
            )
        )
        return (await asyncio.wait_for(self.head.get(), 3)).status

    async def send(self, text="", **kwargs):
        await self.adapter.http_request_chunk(
            LlmInferenceHTTPRequestChunkRequest(
                request_id=self.request_id,
                data=text,
                **kwargs,
            )
        )

    async def read(self):
        return await asyncio.wait_for(self.frames.get(), 3)


def test_silent_websocket_keepalive_frames_and_private_export(tmp_path):
    project = str(uuid4())

    async def scenario():
        reply = '{"type":"response.completed","response":{"output_text":"PRIVATE_RESPONSE"}}'
        release = asyncio.Event()

        async def model(ws):
            assert ws.request.headers["Authorization"] == "Bearer " + TOKEN
            assert await ws.recv() == "PRIVATE_PROMPT"
            await release.wait()
            await ws.send(b"PRIVATE_BINARY")
            await ws.send(reply)
            await ws.wait_closed()

        async with serve(model, "127.0.0.1", 0) as server:
            with diagnostics.diagnostic_run(tmp_path, project, "silent"):
                handler = ModelTransport("auto", ping_interval=0.03, ping_timeout=1)
                client = client_for(handler)
                bridge = RuntimeBridge(handler)

                async def callbacks():
                    url = f"ws://127.0.0.1:{port(server)}/responses?test={TOKEN}"
                    assert await bridge.start(url) == 101
                    await bridge.send("PRIVATE_PROMPT")
                    async with asyncio.timeout(3):
                        while transport_report(client)["websocket"]["pongs_received"] < 2:
                            await asyncio.sleep(0.01)
                    assert transport_report(client)["verdict"] == "unknown"
                    assert not transport_report(client)["keepalive_confirmed"]
                    status = current_transport_status(client)
                    assert status["in_use"] == "websocket" and status["open_websockets"] == 1
                    assert status["last_pong_age_seconds"] is not None
                    release.set()
                    binary = await bridge.read()
                    assert binary.binary and base64.b64decode(binary.data) == b"PRIVATE_BINARY"
                    assert (await bridge.read()).data == reply
                    await bridge.send(end=True)
                    assert (await bridge.read()).end

                # The real SDK reader thread also schedules callbacks without the run context.
                try:
                    await asyncio.create_task(callbacks(), context=contextvars.Context())
                finally:
                    release.set()
                    await handler.aclose()
                return transport_report(client)

    report = asyncio.run(scenario())
    ws = report["websocket"]
    assert report["verdict"] == "websocket_used"
    assert report["keepalive_confirmed"]
    assert ws["opened"] == 1 and ws["pings_sent"] >= ws["pongs_received"] >= 2
    assert ws["responses_completed"] == 1 and ws["closed_abnormally"] == 0
    assert ws["max_seconds_without_frames"] > 0
    # A loopback server is reached directly: no proxy, or bypassed by NO_PROXY or system rules.
    assert sum(ws["proxy_sources"].values()) == 1 and set(ws["proxy_sources"]) <= {"none", "bypass"}
    export = diagnostics.export_diagnostics(tmp_path, project)
    run = export["runs"][0]
    assert run["transport"] == report
    assert export["transport"]["websocket"] == ws
    assert export["transport"]["keepalive_confirmed"]
    assert export["transport"]["execution_id"] == run["execution_id"]
    events = {e["event"]: e for e in run["events"]}
    assert events["transport.websocket_closed"]["pongs_received"] >= 2
    assert events["transport.websocket_closed"]["code"] == 1000
    assert "PRIVATE_" not in json.dumps([report, export])


async def http_reply(reader, writer, send_tail):
    try:
        headers = await reader.readuntil(b"\r\n\r\n")
        assert b"POST /responses " in headers
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nfirst")
        await writer.drain()
        await asyncio.wait_for(send_tail.wait(), 3)
        writer.write(b"later")
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.parametrize("mode", ["auto", "websocket", "http"])
def test_rejected_upgrade_and_followup_http(mode):
    async def scenario():
        handler = ModelTransport(mode)
        client = client_for(handler)
        session = handler.session_options("test")["session_id"]
        bridge = RuntimeBridge(handler)
        send_tail = asyncio.Event()

        def refuse(ws, request):
            return ws.respond(HTTPStatus.FORBIDDEN, TOKEN)

        async def unexpected(ws):
            pytest.fail("upgrade was supposed to fail")

        async with (
            serve(unexpected, "127.0.0.1", 0, process_request=refuse) as ws_server,
            await asyncio.start_server(
                lambda r, w: http_reply(r, w, send_tail), "127.0.0.1", 0
            ) as http_server,
        ):
            assert (
                await bridge.start(f"ws://127.0.0.1:{port(ws_server)}/responses", session=session)
                == 502
            )
            failed = await bridge.read()
            assert failed.end and failed.error and TOKEN not in failed.error.message
            report = transport_report(client)
            assert report["websocket"]["attempts"] == int(mode != "http")
            assert not report["fallback_to_http"]
            assert report["fallback_reason"] == ("upgrade_rejected" if mode == "auto" else None)
            assert report["verdict"] == ("http_forced" if mode == "http" else "unknown")
            options = copilot_adapter.session_transport_options(client, "test")
            assert options["capi"]["enable_web_socket_responses"] == (mode == "websocket")
            if mode == "auto":
                # A resident session may still request an upgrade. The latch prevents a dial.
                assert (
                    await RuntimeBridge(handler).start(
                        f"ws://127.0.0.1:{port(ws_server)}/responses"
                    )
                    == 502
                )
                assert transport_report(client)["websocket"]["attempts"] == 1
            url = f"http://127.0.0.1:{port(http_server)}/responses"
            request = httpx.Request("POST", url, headers={"Authorization": TOKEN}, content=b"{}")
            if mode == "websocket":
                with pytest.raises(ConnectionError):
                    await handler.send_request(request, request_context(url))
                assert transport_report(client)["http"]["requests"] == 0
            else:
                response = await handler.send_request(request, request_context(url, session))
                assert current_transport_status(client)["in_use"] == "http"
                assert request.extensions["timeout"]["read"] is None
                chunks = response.aiter_raw()
                assert await anext(chunks) == b"first"
                send_tail.set()
                assert b"".join([chunk async for chunk in chunks]) == b"later"
                assert current_transport_status(client)["in_use"] is None
                report = transport_report(client)
                assert report["http"]["requests"] == 1 and report["http"]["failures"] == 0
                assert report["fallback_to_http"] == (mode == "auto")
                assert report["http"]["max_seconds_without_frames"] > 0
                assert report["verdict"] == (
                    "websocket_failed_fell_back_to_http" if mode == "auto" else "http_forced"
                )
            await handler.aclose()
            assert TOKEN not in json.dumps(transport_report(client))

    asyncio.run(scenario())


@pytest.mark.parametrize("early", [True, False])
def test_peer_closes_before_or_after_first_model_frame(early):
    async def scenario():
        handler = ModelTransport("auto")
        bridge = RuntimeBridge(handler)

        async def peer(ws):
            await ws.recv()
            if not early:
                await ws.send('{"type":"response.created"}')
            await ws.close(code=1011, reason=TOKEN)

        async with serve(peer, "127.0.0.1", 0) as server:
            assert await bridge.start(f"ws://127.0.0.1:{port(server)}/responses") == 101
            await bridge.send("{}")
            if not early:
                assert not (await bridge.read()).end
            assert (await bridge.read()).end
            await handler.aclose()
        report = handler.report()
        assert not report["fallback_to_http"]
        assert report["fallback_reason"] == ("closed_before_first_frame" if early else None)
        assert report["websocket"]["closed_abnormally"] == 1
        assert report["websocket"]["failure_reasons"] == {
            ("closed_before_first_frame" if early else "abnormal_close"): 1
        }
        assert TOKEN not in json.dumps(report)

    asyncio.run(scenario())


def test_missing_offer_is_distinct_from_missing_metadata():
    handler = ModelTransport("auto")
    client = client_for(handler)
    model_transport.remember_model_catalogue(
        client,
        [
            SimpleNamespace(id="unselected", metadata={"supported_endpoints": ["ws:/responses"]}),
            SimpleNamespace(
                id="selected", metadata={"supported_endpoints": ["/responses"], "junk": TOKEN}
            ),
        ],
    )
    assert handler.report()["model_advertises_websocket"] is None
    assert handler.session_options("selected")["capi"]["enable_web_socket_responses"] is False
    assert handler.report()["verdict"] == "websocket_not_offered_by_model"
    assert handler.session_options("uncatalogued")["capi"]["enable_web_socket_responses"] is True
    assert handler.report()["verdict"] == "unknown"
    assert TOKEN not in json.dumps(handler.report())


def test_real_env_proxy_rejects_connect_then_receives_streaming_http(monkeypatch, caplog):
    async def scenario():
        methods = []

        async def proxy(reader, writer):
            try:
                headers = await reader.readuntil(b"\r\n\r\n")
                methods.append(headers.split(b" ", 1)[0])
                assert b"proxy-authorization: basic " in headers.lower()
                status = b"403 Forbidden" if methods[-1] == b"CONNECT" else b"200 OK"
                writer.write(
                    b"HTTP/1.1 "
                    + status
                    + b"\r\nSet-Cookie: "
                    + TOKEN.encode()
                    + b"\r\nContent-Length: 0\r\n\r\n"
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
            proxy_url = f"http://user:{TOKEN}@127.0.0.1:{port(server)}"
            monkeypatch.setenv("NO_PROXY", "")
            monkeypatch.setenv("WS_PROXY", proxy_url)
            monkeypatch.setenv("HTTP_PROXY", proxy_url)
            handler = ModelTransport("auto")
            bridge = RuntimeBridge(handler)
            assert await bridge.start("ws://127.0.0.1:1/responses") == 502
            assert (await bridge.read()).end
            url = "http://127.0.0.1:1/responses"
            http = RuntimeBridge(handler)
            await http.send("{}", end=True)
            with caplog.at_level(logging.DEBUG, logger="httpcore"):
                assert await http.start(url, transport="http", method="POST") == 200
                assert (await http.read()).end
            assert TOKEN not in caplog.text
            await handler.aclose()
        assert methods == [b"CONNECT", b"POST"]
        report = handler.report()
        assert report["fallback_reason"] == "proxy_error"
        assert report["websocket"]["proxy_sources"] == report["http"]["proxy_sources"] == {"env": 1}
        assert TOKEN not in json.dumps(report)

    asyncio.run(scenario())


def test_cancellation_during_pending_upgrade_does_not_latch_fallback():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def pause(ws, request):
            entered.set()
            await release.wait()
            return ws.respond(HTTPStatus.FORBIDDEN, "")

        async def unused(ws):
            pytest.fail("cancelled handshake reached the model")

        async with serve(unused, "127.0.0.1", 0, process_request=pause) as server:
            handler = ModelTransport("auto")
            bridge = RuntimeBridge(handler)
            opening = asyncio.create_task(bridge.start(f"ws://127.0.0.1:{port(server)}/responses"))
            await asyncio.wait_for(entered.wait(), 2)
            try:
                await bridge.send(cancel=True)
                assert await opening == 499
                assert (await bridge.read()).end
            finally:
                release.set()
            await handler.aclose()
            report = handler.report()
            assert report["websocket"]["attempts"] == 1 and not report["websocket"]["failed"]
            assert not report["fallback_to_http"] and not handler.exchanges and not handler.sockets

    asyncio.run(scenario())


def test_streamed_catalogue_retains_only_endpoint_flags_and_excludes_metadata_requests():
    async def scenario():
        catalog = {
            "data": [
                {"id": "http-model", "supported_endpoints": ["/responses"], "name": TOKEN},
                {"id": "missing"},
            ]
        }
        body = json.dumps(catalog).encode()

        async def catalogue(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        handler = ModelTransport("websocket")
        async with await asyncio.start_server(catalogue, "127.0.0.1", 0) as server:
            url = f"http://127.0.0.1:{port(server)}/models"
            response = await handler.send_request(
                httpx.Request("GET", url), request_context(url, None)
            )
            assert await response.aread() == body
            await response.aclose()
        assert handler.session_options("http-model")["capi"]["enable_web_socket_responses"]
        assert handler.catalogue == {"http-model": False}
        report = handler.report()
        assert report["verdict"] == "websocket_not_offered_by_model"
        assert report["http"]["requests"] == 1 and report["http"]["model_requests"] == 0
        assert TOKEN not in json.dumps(report)
        await handler.aclose()

    asyncio.run(scenario())


def test_read_failure_remains_abrupt_tls_close_without_library_exception_text(monkeypatch):
    class BrokenBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"first"
            raise httpx.ReadError(TOKEN) from ssl.SSLEOFError(8, TOKEN)

    class Pool:
        def __init__(self, **kwargs):
            pass

        async def handle_async_request(self, request):
            return httpx.Response(200, stream=BrokenBody())

        async def aclose(self):
            pass

    async def scenario():
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", Pool)
        url = "http://127.0.0.1/responses"
        handler = ModelTransport("auto")
        response = await handler.send_request(httpx.Request("POST", url), request_context(url))
        with pytest.raises(ConnectionError) as error:
            await response.aread()
        await response.aclose()
        assert TOKEN not in str(error.value)
        assert "abrupt_tls_close" in diagnostics.error_evidence(error.value)["categories"]
        assert handler.report()["http"]["failures"] == 1
        assert handler.report()["verdict"] == "unknown"
        assert handler.report()["http"]["selection_reasons"] == {"request_not_json": 1}
        await handler.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("error", "cause", "phrase", "category"),
    [
        (
            httpx.ReadError,
            ConnectionResetError,
            "connection reset by peer",
            "transport_interrupted",
        ),
        (
            httpx.RemoteProtocolError,
            None,
            "error reading a body from connection: stream disconnected",
            "transport_interrupted",
        ),
        (
            httpx.ReadError,
            None,
            "error reading a body from connection: stream disconnected",
            "transport_interrupted",
        ),
        (
            httpx.ConnectError,
            ssl.SSLCertVerificationError,
            "certificate verify failed",
            "tls_validation",
        ),
        (
            httpx.ReadError,
            ssl.SSLEOFError,
            "peer closed connection without sending TLS close_notify",
            "transport_interrupted",
        ),
        (httpx.ReadTimeout, None, "request timed out", "request_timeout"),
        (httpx.ConnectError, None, "stream disconnected", "transport_interrupted"),
    ],
)
def test_failure_category_survives_sdk_text_bridge(error, cause, phrase, category):
    def fail():
        raise error(TOKEN) from (cause(TOKEN) if cause else None)

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"partial"
            fail()

    during_connect = error is httpx.ConnectError

    async def upstream(request):
        if during_connect:
            fail()
        return httpx.Response(200, stream=BrokenStream())

    async def scenario():
        handler = ModelTransport("http")
        handler.http_pools[None] = httpx.MockTransport(upstream)
        bridge = RuntimeBridge(handler)
        try:
            await bridge.send("{}", end=True)
            status = await bridge.start(
                "http://127.0.0.1/responses", transport="http", method="POST"
            )
            assert status == (502 if during_connect else 200)
            if not during_connect:
                assert not (await bridge.read()).end
            last = await bridge.read()
            assert last.end and last.error.message == "error sending request: " + phrase
            runtime = Exception(
                "Failed to get response from the AI model; retried 5 times "
                "(total retry wait time: 5 seconds) Last error: Failed model HTTP request: "
                + last.error.message
            )
            assert provider_failure_reason(runtime) == category
        finally:
            await handler.aclose()

    asyncio.run(scenario())


def test_failed_parallel_upgrade_preserves_open_exchange_and_attributes_fallback(tmp_path):
    completed = '{"type":"response.completed"}'

    def upgrade(ws, request):
        if request.path == "/reject":
            return ws.respond(HTTPStatus.FORBIDDEN, "")

    async def model(ws):
        assert await ws.recv() == "first"
        await ws.send('{"type":"response.created"}')
        assert await ws.recv() == "second"
        await ws.send(completed)
        await ws.wait_closed()

    async def scenario():
        handler = ModelTransport("auto")
        open_session = handler.session_options("open-model")["session_id"]
        failing_session = handler.session_options("failed-model")["session_id"]
        handler.remember_endpoints("http-model", ["/responses"])
        url = "http://127.0.0.1/responses"
        handler.http_pools[None] = httpx.MockTransport(
            lambda _: httpx.Response(200, stream=httpx.ByteStream(b"{}"))
        )

        async def post(session):
            ctx = request_context(url, session)
            response = await handler.send_request(httpx.Request("POST", url), ctx)
            await response.aread()
            await response.aclose()
            return handler.report()

        async with serve(model, "127.0.0.1", 0, process_request=upgrade) as server:
            base = f"ws://127.0.0.1:{port(server)}"
            first, second = RuntimeBridge(handler), RuntimeBridge(handler)
            try:
                assert await first.start(base + "/responses", session=open_session) == 101
                await first.send("first")
                assert (await first.read()).data == '{"type":"response.created"}'
                assert await second.start(base + "/reject", session=failing_session) == 502
                assert (await second.read()).end
                await first.send("second")
                assert (await first.read()).data == completed
                await first.send(end=True)
                assert (await first.read()).end
                report = await post(handler.session_options("http-model")["session_id"])
                assert report["http"]["selection_reasons"] == {"not_offered": 1}
                assert report["http"]["model_requests_after_fallback"] == 0
                assert not report["fallback_to_http"]
                assert report["verdict"] == "websocket_used"
                assert report["websocket"]["pongs_received"] == 0
                assert not report["keepalive_confirmed"]
                assert summarize_transports([report]) == report
                report = await post(None)
                assert report["http"]["selection_reasons"]["fallback_attribution_unknown"] == 1
                assert report["http"]["model_requests_after_fallback"] == 0
                assert report["verdict"] == "unknown"
                report = await post(handler.session_options("failed-model")["session_id"])
                assert report["http"]["model_requests_after_fallback"] == 1
                assert report["fallback_to_http"]
                assert report["verdict"] == "websocket_failed_fell_back_to_http"
            finally:
                await handler.aclose()

    project = str(uuid4())
    with diagnostics.diagnostic_run(tmp_path, project, "parallel"):
        asyncio.run(scenario())
    run = diagnostics.export_diagnostics(tmp_path, project)["runs"][0]
    (fallback,) = [event for event in run["events"] if event["event"] == "transport.fallback_http"]
    assert fallback["transport_report"]["http"]["model_requests"] == 3
    assert fallback["transport_report"]["http"]["model_requests_after_fallback"] == 1


def test_export_does_not_combine_a_pong_and_a_completion_from_separate_clients():
    silent, quick = empty_transport("auto"), empty_transport("auto")
    silent["websocket"].update(opened=1, pings_sent=1, pongs_received=1)
    quick["websocket"].update(opened=1, responses_completed=1)
    report = summarize_transports([silent, quick])
    assert report["verdict"] == "websocket_used" and not report["keepalive_confirmed"]


def test_threadpool_status_read_cannot_mix_closed_socket_and_later_fallback(monkeypatch):
    async def scenario():
        handler = ModelTransport("auto", ping_interval=0.02)
        client = client_for(handler)
        first, second = RuntimeBridge(handler), RuntimeBridge(handler)
        reading, resume = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()

        def clock():
            if threading.get_ident() != loop_thread:
                loop.call_soon_threadsafe(reading.set)
                assert resume.wait(5)
            return time.monotonic()

        def upgrade(ws, request):
            if request.path == "/reject":
                return ws.respond(HTTPStatus.FORBIDDEN, "")

        async with serve(
            lambda ws: ws.wait_closed(), "127.0.0.1", 0, process_request=upgrade
        ) as server:
            base = f"ws://127.0.0.1:{port(server)}"
            try:
                assert await first.start(base + "/responses") == 101
                async with asyncio.timeout(3):
                    while current_transport_status(client)["last_pong_age_seconds"] is None:
                        await asyncio.sleep(0.01)
                monkeypatch.setattr(model_transport, "time", SimpleNamespace(monotonic=clock))
                # Pause the reader inside its age calculation while the loop publishes
                # two new states. No state ever has both a live socket and a fallback.
                read = asyncio.create_task(asyncio.to_thread(current_transport_status, client))
                await asyncio.wait_for(reading.wait(), 3)
                await first.send(end=True)
                assert (await first.read()).end
                assert await second.start(base + "/reject") == 502
                assert (await second.read()).end
                resume.set()
                before = await read
                after = current_transport_status(client)
                assert before["in_use"] == "websocket" and before["open_websockets"] == 1
                assert before["fallback_reason"] is None
                assert after["in_use"] is None and after["open_websockets"] == 0
                assert after["fallback_reason"] == "upgrade_rejected"
            finally:
                resume.set()
                await handler.aclose()

    asyncio.run(scenario())


def test_completed_http_gap_tracks_only_the_last_fully_read_successful_model_request(monkeypatch):
    now = 0

    class Stream(httpx.AsyncByteStream):
        def __init__(self, gaps, *, drop=False):
            self.gaps, self.drop = gaps, drop

        async def __aiter__(self):
            nonlocal now
            for gap in self.gaps:
                now += gap
                yield b"heartbeat"
            if self.drop:
                now += 44
                raise httpx.ReadError(TOKEN)

    class BrokenClose(Stream):
        async def aclose(self):
            raise ConnectionResetError(TOKEN)

    async def scenario():
        monkeypatch.setattr(model_transport, "time", SimpleNamespace(monotonic=lambda: now))
        handler = ModelTransport("http")
        attempts = iter(
            [
                (200, Stream([], drop=True)),
                (200, Stream([5] * 11)),
                (200, Stream([60])),
                (401, Stream([71])),
                (200, Stream([82])),
                (200, BrokenClose([90])),
                (200, Stream([2])),
            ]
        )

        def upstream(request):
            code, stream = next(attempts)
            return httpx.Response(code, stream=stream)

        handler.http_pools[None] = httpx.MockTransport(upstream)

        async def request(path="responses", *, read=True):
            model = path == "responses"
            url = "http://127.0.0.1/" + path
            response = await handler.send_request(
                httpx.Request("POST" if model else "GET", url),
                request_context(url, "s" if model else None),
            )
            try:
                if read:
                    await response.aread()
                else:
                    await anext(response.aiter_raw())
            finally:
                await response.aclose()
            return handler.report()["http"]["completed_model_request_max_gap_seconds"]

        with pytest.raises(ConnectionError):
            await request()
        assert handler.report()["http"]["completed_model_request_max_gap_seconds"] is None
        assert await request() == 5
        assert handler.report()["http"]["max_seconds_without_frames"] == 44
        assert await request("models") == 5
        assert await request() == 5  # HTTP 401
        assert await request(read=False) == 5  # closed before EOF
        with pytest.raises(ConnectionError) as error:
            await request()
        assert str(error.value) == "error sending request: connection reset by peer"
        assert handler.report()["http"]["completed_model_request_max_gap_seconds"] == 5
        assert await request() == 2
        await handler.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["auto", "http", "websocket"])
def test_new_client_wiring_without_runtime(tmp_path, monkeypatch, mode):
    class SDK:
        def __init__(self, **options):
            self.options = options

    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("COPILOT_CLI_DISABLE_WEBSOCKET_RESPONSES", "1")
    monkeypatch.setenv("COPILOT_CLI_DISABLE_WEBSOCKET_HTTP_FALLBACK", "1")
    connection = SimpleNamespace(env=None, path="fixture")
    monkeypatch.setattr(copilot_adapter, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(copilot_adapter, "native_runtime_connection", lambda: connection)
    monkeypatch.setattr(copilot_adapter, "capture_runtime_identity", lambda *_: None)
    monkeypatch.setattr("copilot.CopilotClient", SDK)
    client = copilot_adapter.new_client(transport=mode)
    assert isinstance(client.options["request_handler"], ModelTransport)
    assert transport_report(client)["mode"] == mode
    assert ("COPILOT_CLI_DISABLE_WEBSOCKET_RESPONSES" in connection.env) == (mode == "http")
    assert ("COPILOT_CLI_DISABLE_WEBSOCKET_HTTP_FALLBACK" in connection.env) == (
        mode == "websocket"
    )


@pytest.mark.parametrize("registry", [True, False], ids=["windows", "other-platform"])
def test_proxy_resolution_matches_the_users_proxy_test(monkeypatch, registry):
    # The fixture clears every *_proxy variable, including git and lowercase variants.
    settings = {"https": "corp:3128"}
    if registry:
        monkeypatch.setattr(urllib.request, "getproxies_registry", lambda: settings, raising=False)
        monkeypatch.setattr(
            urllib.request, "proxy_bypass_registry", lambda h: h == "local.example", raising=False
        )
        monkeypatch.setattr(
            urllib.request, "getproxies", lambda: pytest.fail("expected registry lookup")
        )
    else:
        monkeypatch.delattr(urllib.request, "getproxies_registry", raising=False)
        monkeypatch.delattr(urllib.request, "proxy_bypass_registry", raising=False)
        monkeypatch.setattr(
            urllib.request,
            "getproxies",
            lambda: {**settings, **urllib.request.getproxies_environment()},
        )
        monkeypatch.setattr(urllib.request, "proxy_bypass", lambda h: h == "local.example")
    monkeypatch.delenv("NO_PROXY")
    monkeypatch.setenv("HTTPS_PROXY", "proxy.example:8080")
    assert model_transport._proxy("wss://api.example/responses") == (
        "http://proxy.example:8080",
        "env",
    )
    monkeypatch.setenv("NO_PROXY", "api.example")
    assert model_transport._proxy("wss://api.example/responses") == (None, "bypass")
    monkeypatch.delenv("HTTPS_PROXY")
    monkeypatch.delenv("NO_PROXY")
    assert model_transport._proxy("https://api.example/responses") == ("http://corp:3128", "system")
    monkeypatch.setenv("GIT_HTTP_PROXY", "git.example:8000")
    monkeypatch.setenv("NO_PROXY", "other.example")
    monkeypatch.setenv("HTTP_PROXY", "http-only:8000")
    assert model_transport._proxy("wss://api.example/responses") == ("http://corp:3128", "system")
    assert model_transport._proxy("wss://local.example/responses") == (None, "bypass")
    assert model_transport._proxy("wss://other.example/responses") == (None, "bypass")
    settings.clear()
    assert model_transport._proxy("https://api.example/responses") == (None, "none")


def test_http_transport_trusts_the_system_certificate_store(monkeypatch):
    import ssl

    from app.adapters.outbound.copilot import model_transport

    created = []

    class Pool:
        def __init__(self, **kwargs):
            created.append(kwargs)

        async def handle_async_request(self, request):
            return httpx.Response(200, stream=httpx.ByteStream(b"{}"))

        async def aclose(self):
            pass

    async def scenario():
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", Pool)
        monkeypatch.setattr(model_transport, "_proxy", lambda url: (None, "none"))
        url = "https://api.example/responses"
        handler = ModelTransport("http")
        response = await handler.send_request(httpx.Request("POST", url), request_context(url))
        await response.aread()
        await response.aclose()
        await handler.aclose()

    asyncio.run(scenario())
    assert isinstance(created[0]["verify"], ssl.SSLContext)
