"""Offline transport acceptance through the installed SDK adapter and loopback servers."""

import asyncio
import base64
import contextvars
import json
import logging
import ssl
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

from app import copilot_adapter, diagnostics, model_transport
from app.model_transport import ModelTransport, current_transport_status, transport_report

TOKEN = "PRIVATE_FIXTURE_TOKEN"


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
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

    async def start(self, url, *, transport="websocket", method="GET"):
        await self.adapter.http_request_start(
            LlmInferenceHTTPRequestStartRequest(
                method=method,
                url=url,
                request_id=self.request_id,
                session_id="session",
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
    assert ws["opened"] == 1 and ws["pings_sent"] >= ws["pongs_received"] >= 2
    assert ws["responses_completed"] == 1 and ws["closed_abnormally"] == 0
    assert ws["max_seconds_without_frames"] > 0
    # A loopback server is reached directly: no proxy, or bypassed by NO_PROXY or system rules.
    assert sum(ws["proxy_sources"].values()) == 1 and set(ws["proxy_sources"]) <= {"none", "bypass"}
    export = diagnostics.export_diagnostics(tmp_path, project)
    run = export["runs"][0]
    assert run["transport"] == report
    assert export["transport"]["websocket"] == ws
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
            assert await bridge.start(f"ws://127.0.0.1:{port(ws_server)}/responses") == 502
            failed = await bridge.read()
            assert failed.end and failed.error and TOKEN not in failed.error.message
            report = transport_report(client)
            assert report["websocket"]["attempts"] == int(mode != "http")
            assert report["fallback_to_http"] == (mode == "auto")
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
                response = await handler.send_request(request, request_context(url))
                assert current_transport_status(client)["in_use"] == "http"
                assert request.extensions["timeout"]["read"] is None
                chunks = response.aiter_raw()
                assert await anext(chunks) == b"first"
                send_tail.set()
                assert b"".join([chunk async for chunk in chunks]) == b"later"
                assert current_transport_status(client)["in_use"] is None
                report = transport_report(client)
                assert report["http"]["requests"] == 1 and report["http"]["failures"] == 0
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
        assert report["fallback_to_http"] == early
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
        assert handler.report()["http"]["selection_reasons"] == {
            "runtime_selected_http_without_endpoint_metadata": 1
        }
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


def test_proxy_resolution_matches_the_users_proxy_test(monkeypatch):
    from app import model_transport

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "WS_PROXY", "WSS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "proxy.example:8080")
    assert model_transport._proxy("wss://api.example/responses") == (
        "http://proxy.example:8080",
        "env",
    )
    monkeypatch.setenv("NO_PROXY", "api.example")
    assert model_transport._proxy("wss://api.example/responses") == (None, "bypass")
    monkeypatch.delenv("HTTPS_PROXY")
    monkeypatch.delenv("NO_PROXY")
    # Without environment variables the system settings (Windows registry) apply.
    monkeypatch.setattr(model_transport, "getproxies", lambda: {"https": "corp:3128"})
    monkeypatch.setattr(model_transport, "proxy_bypass", lambda host: False)
    assert model_transport._proxy("https://api.example/responses") == ("http://corp:3128", "system")
    monkeypatch.setattr(model_transport, "getproxies", dict)
    assert model_transport._proxy("https://api.example/responses") == (None, "none")


def test_http_transport_trusts_the_system_certificate_store(monkeypatch):
    import ssl

    from app import model_transport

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
