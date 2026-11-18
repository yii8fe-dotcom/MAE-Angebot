"""MAE's per-client CAPI transport. Only protocol metadata enters diagnostics."""

# ruff: noqa: BLE001 -- never send an unsanitized transport exception over SDK stdio.
import asyncio
import contextvars
import json
import logging
import socket
import ssl
import time
from contextlib import suppress
from functools import partial
from typing import Literal
from urllib.parse import urlsplit
from urllib.request import (
    getproxies,
    getproxies_environment,
    proxy_bypass,
    proxy_bypass_environment,
)
from uuid import uuid4

import httpx
from copilot.copilot_request_handler import (
    CopilotRequestHandler,
    CopilotWebSocketCloseStatus,
    CopilotWebSocketHandler,
)
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import (
    ConnectionClosed,
    InvalidHandshake,
    InvalidProxy,
    InvalidStatus,
    ProxyError,
)
from websockets.frames import Frame

from . import diagnostics
from .diagnostic_transport import empty_transport, transport_verdict

TransportMode = Literal["auto", "websocket", "http"]
_WS_LOG = logging.getLogger("mae.model_websocket")
_WS_LOG.disabled = True  # websockets' DEBUG logger can print headers and frame bodies.
_MODEL_IO = contextvars.ContextVar("mae_model_io", default=False)


def _allow_http_log(_record):
    return not _MODEL_IO.get()


# httpcore's DEBUG traces include raw response headers. Scope suppression to the
# SDK exchange (including its child tasks), so other HTTP clients keep their logging.
for _component in ("connection", "http11", "http2", "proxy", "socks"):
    logging.getLogger("httpcore." + _component).addFilter(_allow_http_log)


_HANDSHAKE_HEADERS = {
    "host",
    "connection",
    "content-length",
    "transfer-encoding",
    "keep-alive",
    "upgrade",
    "proxy-connection",
    "proxy-authorization",
    "te",
    "trailer",
    "sec-websocket-key",
    "sec-websocket-version",
    "sec-websocket-extensions",
}


def _count(counts, key):
    counts[key] = counts.get(key, 0) + 1


def _proxy(url):
    """The proxy for one URL and its source, resolved like the user's proxy test.

    Environment variables win; without them Python reads the system settings (on
    Windows the registry). PAC scripts are not evaluated. Returns (proxy, source).
    The system lookup may resolve the host name, so callers run this in a thread.
    """
    parsed = urlsplit(url)
    host = parsed.netloc.rsplit("@", 1)[-1]
    proxies, source = getproxies_environment(), "env"
    if not proxies:
        proxies, source = getproxies(), "system"
    if not proxies:
        return None, "none"
    try:
        bypass = proxy_bypass_environment(host, proxies) if source == "env" else proxy_bypass(host)
    except Exception:
        bypass = False
    if bypass:
        return None, "bypass"
    schemes = {
        "ws": ("ws", "https", "http", "all"),
        "wss": ("wss", "https", "all"),
        "http": ("http", "all"),
        "https": ("https", "all"),
    }
    value = next((proxies[s] for s in schemes[parsed.scheme] if proxies.get(s)), None)
    if not value:
        return None, "none"
    return ("http://" + value if "://" not in value else value), source


_TLS = None


def _tls_context():
    """The platform trust store (Windows certificate store), not certifi alone.

    A proxy that inspects TLS presents a company certificate that is installed in
    the system store; the native runtime and the user's proxy test trust it.
    """
    global _TLS
    if _TLS is None:
        _TLS = ssl.create_default_context()
    return _TLS


def _failure_reason(exc):
    if isinstance(exc, (ProxyError, InvalidProxy, httpx.ProxyError)):
        return "proxy_error"
    if isinstance(exc, InvalidStatus):
        return "upgrade_rejected"
    if isinstance(exc, InvalidHandshake):
        return "handshake_error"
    # httpx wraps httpcore, which in turn wraps the platform TLS/socket error.
    for _ in range(8):
        if (
            isinstance(exc, ssl.SSLEOFError)
            or "without sending tls close_notify" in str(exc).lower()
        ):
            return "abrupt_tls_close"
        if isinstance(exc, ssl.SSLError):
            return "tls_error"
        if isinstance(exc, socket.gaierror):
            return "dns_error"
        if isinstance(exc, ConnectionRefusedError):
            return "connection_refused"
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            return "timeout"
        exc = exc.__cause__ or exc.__context__
        if exc is None:
            break
    return "connection_error"


def _transport_error(reason):
    # The SDK forwards exception messages over stdio. Never forward library exception text.
    technical = {
        "abrupt_tls_close": "peer closed connection without sending TLS close_notify",
        "connection_refused": "connection refused",
        "dns_error": "getaddrinfo failed",
        "timeout": "request timed out",
    }
    return ConnectionError("error sending request: " + technical.get(reason, reason))


def _handler(client):
    return getattr(client, "_mae_model_transport", None)


def transport_report(client) -> dict:
    handler = _handler(client)
    return handler.report() if handler else empty_transport()


def current_transport_status(client) -> dict:
    handler = _handler(client)
    return {
        "in_use": (
            "http"
            if handler and handler.active_model_http
            else "websocket"
            if handler and handler.sockets
            else None
        ),
        "open_websockets": len(handler.sockets) if handler else 0,
        "last_pong_age_seconds": round(time.monotonic() - handler.last_pong, 3)
        if handler and handler.last_pong is not None
        else None,
        "fallback_reason": handler.fallback_reason if handler else None,
    }


def remember_model_catalogue(client, models):
    handler = _handler(client)
    if handler:
        for model in models:
            metadata = getattr(model, "metadata", None)
            if isinstance(metadata, dict):
                handler.remember_endpoints(model.id, metadata.get("supported_endpoints"))


class ModelTransport(CopilotRequestHandler):
    def __init__(self, mode: TransportMode, *, ping_interval=10, ping_timeout=20):
        if mode not in ("auto", "websocket", "http"):
            raise ValueError("Unbekannter Modelltransport.")
        self.mode = mode
        self.ping_interval = ping_interval
        self.ping_timeout = ping_timeout
        self.client_id = str(uuid4())
        # SDK 1.0.13 dispatches stdio callbacks from its reader thread; those tasks
        # do not inherit the analysis run's context variables.
        self.diagnostic_context = contextvars.copy_context()
        state = empty_transport(mode)
        self.ws, self.http = state["websocket"], state["http"]
        self.sockets = set()
        self.last_pong = self.fallback_reason = None
        self.active_model_http = set()
        self.catalogue = {}
        self.selected_models = set()
        self.http_pools = {}
        self.http_activity = {}
        self.exchanges = {}
        self.closed = False
        self.emit("configured")

    def remember_endpoints(self, model, endpoints):
        if (
            isinstance(model, str)
            and isinstance(endpoints, list)
            and all(isinstance(value, str) for value in endpoints)
        ):
            self.catalogue[model] = "ws:/responses" in endpoints

    def session_options(self, model):
        offered = self.catalogue.get(model)
        enabled = self.mode == "websocket" or (
            self.mode == "auto" and self.fallback_reason is None and offered is not False
        )
        if model not in self.selected_models:
            self.selected_models.add(model)
            self.emit(
                "model_selected",
                model_advertises_websocket=offered,
                enable_web_socket_responses=enabled,
            )
        return {"capi": {"enable_web_socket_responses": enabled}}

    def offer(self):
        values = {self.catalogue.get(model) for model in self.selected_models}
        if len(values) == 1 and None not in values:
            return values.pop(), "catalogue_metadata"
        if len(values) > 1:
            return None, "mixed_or_unknown_models"
        if self.ws["attempts"] and len(self.selected_models) <= 1:
            return True, "runtime_selected_websocket"
        return None, "endpoint_metadata_unavailable"

    def report(self):
        now = time.monotonic()
        offered, basis = self.offer()
        ws = {
            **self.ws,
            "failure_reasons": dict(self.ws["failure_reasons"]),
            "proxy_sources": dict(self.ws["proxy_sources"]),
        }
        http = {
            **self.http,
            "selection_reasons": dict(self.http["selection_reasons"]),
            "proxy_sources": dict(self.http["proxy_sources"]),
        }
        for section, clocks in (
            (ws, [s.last_frame for s in self.sockets.copy()]),
            (http, self.http_activity.copy().values()),
        ):
            section["max_seconds_without_frames"] = round(
                max([section["max_seconds_without_frames"], *(now - clock for clock in clocks)]), 3
            )
        result = {
            "mode": self.mode,
            "model_advertises_websocket": offered,
            "model_offer_basis": basis,
            "websocket": ws,
            "http": http,
            "fallback_to_http": self.fallback_reason is not None,
            "fallback_reason": self.fallback_reason,
        }
        result["verdict"] = transport_verdict(result)
        return result

    def emit(self, event, **fields):
        self.diagnostic_context.run(
            diagnostics.runtime_event,
            "transport." + event,
            {"transport_client_id": self.client_id, "transport_report": self.report(), **fields},
        )

    def failed(self, reason, *, early, status_code=None):
        self.ws["failed"] += 1
        _count(self.ws["failure_reasons"], reason)
        self.emit("websocket_failed", reason=reason, status_code=status_code)
        if self.mode == "auto" and early and not self.fallback_reason:
            # The native dispatcher reissues its own (possibly multi-turn) request over HTTP.
            # Already-created sessions may ask again. Reject those before any network I/O.
            self.fallback_reason = reason
            self.emit("fallback_http", reason=reason)

    async def open_websocket(self, ctx):
        if self.closed or self.mode == "http" or self.fallback_reason:
            raise ConnectionError("WebSocket-Transport deaktiviert")
        handler = _WebSocket(ctx, self)
        # Establish before returning: SDK 1.0.13 otherwise disposes the handler on open
        # failure and sends a normal end frame instead of the failed upgrade head.
        await handler.connect()
        return handler

    async def _dispatch(self, exchange):
        if self.closed:
            raise ConnectionError("Modelltransport geschlossen")
        task = asyncio.current_task()
        self.exchanges[task] = exchange.cancel_event
        token = _MODEL_IO.set(True)
        try:
            await super()._dispatch(exchange)
        finally:
            _MODEL_IO.reset(token)
            self.exchanges.pop(task, None)

    async def _handle_web_socket(self, exchange, ctx):
        # The 1.0.13 SDK leaves its request-body pump waiting when upstream closes
        # first and doesn't cancel an in-progress upgrade. Own these two task lifetimes.
        async def forward():
            handler = await self.open_websocket(ctx)
            try:
                await ctx._bridge.start()

                async def send_frames():
                    async for frame in exchange.request_body:
                        # The SDK body iterator exposes bytes for both wire types.
                        # CAPI sends JSON text. Preserve arbitrary non-UTF8 bytes.
                        try:
                            message = frame.decode("utf-8")
                        except UnicodeDecodeError:
                            message = frame
                        await handler.send_request_message(message)
                        del message
                        del frame

                async with asyncio.TaskGroup() as group:
                    sender = group.create_task(send_frames())
                    try:
                        await asyncio.wait(
                            (sender, handler._completion), return_when=asyncio.FIRST_COMPLETED
                        )
                    finally:
                        sender.cancel()
            finally:
                await handler.aclose()

        task = asyncio.create_task(forward())
        cancel = asyncio.create_task(ctx.cancel_event.wait())
        try:
            await asyncio.wait((task, cancel), return_when=asyncio.FIRST_COMPLETED)
            if cancel.done():
                raise ConnectionError("Request cancelled by runtime")
            await task
        finally:
            cancel.cancel()
            task.cancel()
            await asyncio.gather(cancel, task, return_exceptions=True)

    async def send_request(self, request, ctx):
        path = request.url.path.rstrip("/")
        inference = request.method == "POST" and (
            ctx.session_id is not None
            or path.endswith(("/responses", "/chat/completions", "/messages"))
        )
        if self.closed:
            raise ConnectionError("Modelltransport geschlossen")
        if inference and self.mode == "websocket":
            self.http["blocked_model_requests"] += 1
            _count(self.http["selection_reasons"], "websocket_required")
            self.emit("http_blocked", reason="websocket_required")
            raise ConnectionError("Die Runtime hat HTTP gewählt. Dieser Test erfordert WebSocket.")
        self.http["requests"] += 1
        if inference:
            self.active_model_http.add(ctx.request_id)
            self.http["model_requests"] += 1
            if self.fallback_reason:
                self.http["model_requests_after_fallback"] += 1
                reason = "websocket_failed"
            elif self.mode == "http":
                reason = "http_forced"
            else:
                offered, basis = self.offer()
                reason = (
                    "mixed_or_unknown_models"
                    if basis == "mixed_or_unknown_models"
                    else {
                        False: "not_offered",
                        True: "runtime_selected_http_despite_offer",
                        None: "runtime_selected_http_without_endpoint_metadata",
                    }[offered]
                )
            _count(self.http["selection_reasons"], reason)
        self.http_activity[ctx.request_id] = time.monotonic()
        catalogue = request.method == "GET" and path.endswith("/models")
        try:
            proxy, source = await asyncio.to_thread(_proxy, str(request.url))
            _count(self.http["proxy_sources"], source)
            self.emit("http_request", proxy_source=source, model_request=inference)
            if catalogue:
                request.headers["Accept-Encoding"] = "identity"
            pool = self.http_pools.get(proxy)
            if pool is None:
                pool = self.http_pools[proxy] = httpx.AsyncHTTPTransport(
                    proxy=proxy, verify=_tls_context()
                )
            # The outer task deadline covers model processing. No shorter read deadline.
            request.extensions["timeout"] = httpx.Timeout(None, connect=15).as_dict()
            response = await pool.handle_async_request(request)
            self.http_tick(ctx.request_id)
            response.stream = _HTTPStream(
                self,
                response.stream,
                ctx.request_id,
                failed=response.is_error,
                catalogue=catalogue
                and response.is_success
                and response.headers.get("content-encoding", "identity") == "identity",
            )
            return response
        except asyncio.CancelledError:
            self.http_end(ctx.request_id, failed=False)
            raise
        except Exception as exc:
            self.http_end(ctx.request_id, failed=True)
            raise _transport_error(_failure_reason(exc)) from None

    def http_tick(self, request_id):
        now = time.monotonic()
        previous = self.http_activity.get(request_id)
        if previous is not None:
            self.http["max_seconds_without_frames"] = max(
                self.http["max_seconds_without_frames"], now - previous
            )
            self.http_activity[request_id] = now

    def http_end(self, request_id, *, failed):
        self.http_tick(request_id)
        self.http_activity.pop(request_id, None)
        self.active_model_http.discard(request_id)
        self.http["failures"] += int(failed)
        self.emit("http_finished", failed=failed)

    async def aclose(self):
        if self.closed:
            return
        self.closed = True
        try:
            pending = self.exchanges.copy()
            for cancellation in pending.values():
                cancellation.set()
            if pending:
                # Before the SDK receives the end of an HTTP request body it may
                # still be waiting in its body queue, outside its cancellation guard.
                _, blocked = await asyncio.wait(pending, timeout=2)
                for task in blocked:
                    task.cancel()
                await asyncio.gather(*blocked, return_exceptions=True)
            await asyncio.gather(
                *(s.aclose() for s in self.sockets.copy()),
                *(p.aclose() for p in self.http_pools.values()),
            )
        finally:
            self.http_pools.clear()
            self.emit("client_closed")
            self.diagnostic_context = contextvars.Context()


class _HTTPStream(httpx.AsyncByteStream):
    def __init__(self, owner, stream, request_id, *, failed, catalogue):
        self.owner, self.stream, self.request_id = owner, stream, request_id
        self.failed, self.catalogue, self.closed = failed, catalogue, False

    async def __aiter__(self):
        # The typed SDK can discard CAPI's top-level supported_endpoints. Extract only
        # the advertised flag alongside the existing catalogue transfer, without a probe.
        catalog = bytearray() if self.catalogue else None
        try:
            async for chunk in self.stream:
                self.owner.http_tick(self.request_id)
                if catalog is not None:
                    if len(catalog) + len(chunk) <= 2 * 1024 * 1024:
                        catalog.extend(chunk)
                    else:
                        catalog = None
                yield chunk
        except Exception as exc:
            self.failed = True
            raise _transport_error(_failure_reason(exc)) from None
        if catalog:
            with suppress(ValueError, RecursionError, UnicodeError):
                payload = json.loads(catalog)
                models = payload.get("data") if isinstance(payload, dict) else None
                if isinstance(models, list):
                    for model in models:
                        if isinstance(model, dict):
                            self.owner.remember_endpoints(
                                model.get("id"), model.get("supported_endpoints")
                            )

    async def aclose(self):
        if not self.closed:
            self.closed = True
            try:
                await self.stream.aclose()
            finally:
                self.owner.http_end(self.request_id, failed=self.failed)


class _PingConnection(ClientConnection):
    def __init__(self, *args, observer, **kwargs):
        super().__init__(*args, **kwargs)
        self.observer = observer

    async def ping(self, data=None):
        acknowledged = await super().ping(data)
        self.observer.pings += 1
        self.observer.owner.ws["pings_sent"] += 1
        acknowledged.add_done_callback(self.observer.pong)
        return acknowledged

    def process_event(self, event):
        if isinstance(event, Frame):
            self.observer.frame()
        super().process_event(event)


def _completed_response(message):
    marker = '"response.completed"' if isinstance(message, str) else b'"response.completed"'
    if marker in message:
        with suppress(ValueError, UnicodeError, RecursionError):
            envelope = json.loads(message)
            return isinstance(envelope, dict) and envelope.get("type") == "response.completed"
    return False


class _WebSocket(CopilotWebSocketHandler):
    def __init__(self, ctx, owner):
        super().__init__(ctx)
        self.owner = owner
        self.started = self.last_frame = time.monotonic()
        self.pings = self.pongs = self.completed = 0
        self.received = self.proved = self.closing = False
        self.socket = self.reader = None

    async def connect(self):
        owner = self.owner
        owner.ws["attempts"] += 1
        try:
            proxy, source = await asyncio.to_thread(_proxy, self.context.url)
            _count(owner.ws["proxy_sources"], source)
            owner.emit("websocket_attempt", proxy_source=source)
            headers = [
                (k, v)
                for k, values in self.context.headers.items()
                if k.lower() not in _HANDSHAKE_HEADERS
                for v in values
            ]
            self.socket = await connect(
                self.context.url,
                additional_headers=headers,
                # websockets uses ssl.create_default_context() for wss:// like the
                # user's proxy test; an explicit context is invalid for ws:// tests.
                proxy=proxy,
                ping_interval=owner.ping_interval,
                ping_timeout=owner.ping_timeout,
                close_timeout=2,
                logger=_WS_LOG,
                create_connection=partial(_PingConnection, observer=self),
                max_size=None,  # CAPI completion frames can contain the entire structured result.
            )
        except Exception as exc:
            reason = _failure_reason(exc)
            status = getattr(getattr(exc, "response", None), "status_code", None)
            owner.failed(
                reason,
                early=True,
                status_code=status if type(status) is int and 100 <= status <= 599 else None,
            )
            raise _transport_error(reason) from None
        self.started = self.last_frame = time.monotonic()
        owner.ws["opened"] += 1
        owner.sockets.add(self)
        owner.emit(
            "websocket_opened", proxy_source=source, ping_interval_seconds=owner.ping_interval
        )
        self.reader = asyncio.create_task(self.receive())

    def frame(self):
        now = time.monotonic()
        self.owner.ws["max_seconds_without_frames"] = max(
            self.owner.ws["max_seconds_without_frames"], now - self.last_frame
        )
        self.last_frame = now

    def prove(self):
        if self.pongs and self.completed and not self.proved:
            self.proved = True
            self.owner.ws["connections_with_pong_and_completion"] += 1

    def pong(self, future):
        if not future.cancelled() and future.exception() is None:
            self.pongs += 1
            self.owner.ws["pongs_received"] += 1
            self.owner.last_pong = time.monotonic()
            self.prove()
            # Retain a periodic checkpoint for exports taken during long silent calls.
            if self.pongs == 1 or self.pongs % 6 == 0:
                self.owner.emit("websocket_pong")

    async def send_request_message(self, data):
        if self.owner.fallback_reason:
            await self.close(CopilotWebSocketCloseStatus(error=ConnectionError("HTTP fallback")))
            return
        try:
            await self.socket.send(data)
        except ConnectionClosed:
            # The receive loop owns the close classification and fallback decision.
            await self._completion

    async def receive(self):
        reason = None
        try:
            async for message in self.socket:
                self.received = True
                await self.send_response_message(message)
                if _completed_response(message):
                    self.completed += 1
                    self.owner.ws["responses_completed"] += 1
                    self.prove()
                    self.owner.emit("websocket_response_completed")
                del message
        except ConnectionClosed:
            reason = "abnormal_close"
        except Exception:
            reason = "forwarding_error"
        if self.closing or self.context.cancel_event.is_set():
            return
        if not self.received:
            reason = "closed_before_first_frame"
        if reason:
            self.owner.failed(reason, early=not self.received)
        await self.close(
            CopilotWebSocketCloseStatus(error=_transport_error(reason)) if reason else None
        )

    async def close(self, status=None):
        if self.closing:
            return
        self.closing = True
        try:
            await self.socket.close()
            if not self.owner.closed and not self.context.cancel_event.is_set():
                await super().close(status)
        finally:
            self.frame()
            self.owner.sockets.discard(self)
            code = self.socket.close_code
            abnormal = code not in (1000, 1001, 1005)
            self.owner.ws["closed_abnormally"] += int(abnormal)
            self.owner.emit(
                "websocket_closed",
                code=code,
                abnormal=abnormal,
                seconds_open=round(time.monotonic() - self.started, 3),
                pings_sent=self.pings,
                pongs_received=self.pongs,
            )
            if not self._completion.done():
                self._completion.set_result(status or CopilotWebSocketCloseStatus.normal_closure())

    async def aclose(self):
        await self.close()
        if self.reader and self.reader is not asyncio.current_task():
            if not self.reader.done() and (
                self.owner.closed or self.context.cancel_event.is_set() or self._completion.done()
            ):
                self.reader.cancel()
            await asyncio.gather(self.reader, return_exceptions=True)
