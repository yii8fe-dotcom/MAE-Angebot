"""MAE's per-client CAPI transport. Only protocol metadata enters diagnostics."""

# ruff: noqa: BLE001 -- never send an unsanitized transport exception over SDK stdio.
import asyncio
import contextvars
import json
import logging
import socket
import ssl
import time
import urllib.request
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from typing import Literal
from urllib.parse import urlsplit, urlunsplit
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
# The runtime's HTTP Responses headers carry auth and integration IDs; these do not
# belong on a WebSocket handshake.
_BRIDGE_SKIP_HEADERS = _HANDSHAKE_HEADERS | {"accept", "accept-encoding", "content-type"}
_BRIDGE_DROP_FIELDS = {"stream", "stream_options"}
_TERMINAL_EVENTS = {"response.completed", "response.failed", "response.incomplete", "error"}
# Larger requests (several scanned images) stay on HTTP; CAPI limits WebSocket messages.
WS_BRIDGE_MAX_BYTES = 8_000_000
# Completion events carry the whole answer (up to the output limit), never this much.
WS_BRIDGE_MAX_EVENT_BYTES = 32_000_000


def _count(counts, key):
    counts[key] = counts.get(key, 0) + 1


def _proxy(url):
    """The proxy for one URL and its source, resolved like the user's proxy test.

    Per-destination environment settings win over system settings (on Windows
    the registry). PAC scripts are not evaluated. Returns (proxy, source).
    The system lookup may resolve the host name, so callers run this in a thread.
    """
    parsed = urlsplit(url)
    host = parsed.netloc.rsplit("@", 1)[-1]
    env = urllib.request.getproxies_environment()
    if urllib.request.proxy_bypass_environment(host, env):
        return None, "bypass"
    schemes = {
        "ws": ("ws", "https", "http", "all"),
        "wss": ("wss", "https", "all"),
        "http": ("http", "all"),
        "https": ("https", "all"),
    }

    def for_destination(proxies):
        return next((proxies[s] for s in schemes[parsed.scheme] if proxies.get(s)), None)

    value, source = for_destination(env), "env"
    if not value:
        registry = getattr(urllib.request, "getproxies_registry", None)
        system = (
            registry()
            if registry
            else {k: v for k, v in urllib.request.getproxies().items() if k not in env}
        )
        value, source = for_destination(system), "system"
        if not value:
            return None, "none"
        bypass = getattr(urllib.request, "proxy_bypass_registry", urllib.request.proxy_bypass)
        if bypass(host):
            return None, "bypass"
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
    # httpx wraps httpcore, which in turn wraps the platform TLS/socket error.
    reason = "connection_error"
    for _ in range(8):
        message = str(exc).lower()
        if isinstance(exc, ssl.SSLCertVerificationError) or any(
            phrase in message
            for phrase in ("certificate_verify_failed", "certificate verify failed")
        ):
            return "certificate_verification"
        if isinstance(exc, ssl.SSLEOFError) or "without sending tls close_notify" in message:
            return "abrupt_tls_close"
        if isinstance(exc, ConnectionResetError) or "connection reset" in message:
            return "connection_reset"
        if isinstance(exc, socket.gaierror):
            return "dns_error"
        if isinstance(exc, ConnectionRefusedError):
            return "connection_refused"
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            return "timeout"
        if isinstance(exc, (ProxyError, InvalidProxy, httpx.ProxyError)):
            reason = "proxy_error"
        elif isinstance(exc, InvalidStatus):
            reason = "upgrade_rejected"
        elif isinstance(exc, InvalidHandshake):
            reason = "handshake_error"
        elif isinstance(exc, ssl.SSLError):
            reason = "tls_error"
        elif isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError)):
            reason = "stream_interrupted"
        exc = exc.__cause__ or exc.__context__
        if exc is None:
            break
    return reason


def _transport_error(reason):
    # The SDK forwards exception messages over stdio. Never forward library exception text.
    technical = {
        "certificate_verification": "certificate verify failed",
        "connection_reset": "connection reset by peer",
        "stream_interrupted": "error reading a body from connection: stream disconnected",
        "abrupt_tls_close": "peer closed connection without sending TLS close_notify",
        "connection_refused": "connection refused",
        "dns_error": "getaddrinfo failed",
        "timeout": "request timed out",
        "tls_error": "TLS error",
        "upgrade_rejected": "upgrade rejected",
        "proxy_error": "proxy error",
        "handshake_error": "handshake error",
    }
    return ConnectionError("error sending request: " + technical.get(reason, "stream disconnected"))


def _handler(client):
    return getattr(client, "_mae_model_transport", None)


def transport_report(client) -> dict:
    handler = _handler(client)
    return handler.report() if handler else empty_transport()


def current_transport_status(client) -> dict:
    handler = _handler(client)
    in_use, count, pong, fallback = handler.status if handler else (None, 0, None, None)
    return {
        "in_use": in_use,
        "open_websockets": count,
        "last_pong_age_seconds": round(time.monotonic() - pong, 3) if pong is not None else None,
        "fallback_reason": fallback,
    }


def remember_model_catalogue(client, models):
    handler = _handler(client)
    if handler:
        for model in models:
            metadata = getattr(model, "metadata", None)
            if isinstance(metadata, dict):
                handler.remember_endpoints(model.id, metadata.get("supported_endpoints"))


@dataclass
class _HTTPActivity:
    last_frame: float
    max_gap: float = 0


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
        self.session_models = {}
        self.native_websocket_attempts = 0
        self.model_fallback_reasons = {}
        self.http_pools = {}
        self.http_activity = {}
        self.exchanges = {}
        self.closed = False
        self.publish_status()
        self.emit("configured")

    def publish_status(self):
        # FastAPI's threadpool reads only this atomically replaced tuple.
        in_use = "http" if self.active_model_http else "websocket" if self.sockets else None
        self.status = (in_use, len(self.sockets), self.last_pong, self.fallback_reason)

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
        session_id = str(uuid4())
        # The SDK echoes this ID in transport callbacks. With automatic model
        # selection it doesn't expose which model actually handled the request.
        if model and model != "auto":
            self.session_models[session_id] = model
        return {"session_id": session_id, "capi": {"enable_web_socket_responses": enabled}}

    def offer(self):
        values = {self.catalogue.get(model) for model in self.selected_models}
        if len(values) == 1 and None not in values:
            return values.pop(), "catalogue_metadata"
        if len(values) > 1:
            return None, "mixed_or_unknown_models"
        if self.native_websocket_attempts and len(self.selected_models) <= 1:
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
            (http, [activity.last_frame for activity in self.http_activity.values()]),
        ):
            section["max_seconds_without_frames"] = round(
                max([section["max_seconds_without_frames"], *(now - clock for clock in clocks)]), 3
            )
        result = {
            "mode": self.mode,
            "model_advertises_websocket": offered,
            "model_offer_basis": basis,
            "websocket": ws,
            "keepalive_confirmed": bool(ws["connections_with_pong_and_completion"]),
            "http": http,
            "fallback_to_http": bool(http["model_requests_after_fallback"]),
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

    def failed(self, reason, *, early, session_id, status_code=None):
        self.ws["failed"] += 1
        _count(self.ws["failure_reasons"], reason)
        if self.mode == "auto" and early:
            self.model_fallback_reasons.setdefault(self.session_models.get(session_id), reason)
            if self.fallback_reason is None:
                # Reject future upgrades. The native dispatcher owns the retry over HTTP.
                self.fallback_reason = reason
                self.publish_status()
        self.emit("websocket_failed", reason=reason, status_code=status_code)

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

    def http_selection_reason(self, model):
        if self.mode == "http":
            return "http_forced"
        offered = self.catalogue.get(model)
        if self.fallback_reason:
            if model is not None and model in self.model_fallback_reasons:
                return "websocket_failed"
            if model is None or None in self.model_fallback_reasons:
                return "fallback_attribution_unknown"
            if offered is not False:
                return "other_model_websocket_failed"
        return {
            False: "not_offered",
            True: "runtime_selected_http_despite_offer",
            None: "runtime_selected_http_without_endpoint_metadata",
        }[offered]

    async def send_request(self, request, ctx):
        path = request.url.path.rstrip("/")
        inference = request.method == "POST" and (
            ctx.session_id is not None
            or path.endswith(("/responses", "/chat/completions", "/messages"))
        )
        if self.closed:
            raise ConnectionError("Modelltransport geschlossen")
        skipped = None
        if inference and self.mode != "http" and path.endswith("/responses"):
            response, skipped = await self.bridge(request, ctx)
            if response is not None:
                return response
        if inference and self.mode == "websocket":
            self.http["blocked_model_requests"] += 1
            _count(self.http["selection_reasons"], "websocket_required")
            self.emit("http_blocked", reason="websocket_required")
            raise ConnectionError("Die Runtime hat HTTP gewählt. Dieser Test erfordert WebSocket.")
        self.http["requests"] += 1
        if inference:
            self.active_model_http.add(ctx.request_id)
            self.publish_status()
            self.http["model_requests"] += 1
            model = self.session_models.get(ctx.session_id)
            reason = skipped or self.http_selection_reason(model)
            _count(self.http["selection_reasons"], reason)
            if reason == "websocket_failed":
                self.http["model_requests_after_fallback"] += 1
                if self.http["model_requests_after_fallback"] == 1:
                    self.emit(
                        "fallback_http",
                        reason=self.model_fallback_reasons.get(model, self.fallback_reason),
                    )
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
            self.http_activity[ctx.request_id] = _HTTPActivity(time.monotonic())
            response = await pool.handle_async_request(request)
            self.http_tick(ctx.request_id)
            response.stream = _HTTPStream(
                self,
                response.stream,
                ctx.request_id,
                failed=response.is_error,
                successful_model=inference and response.is_success,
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

    async def bridge(self, request, ctx):
        """Send one Responses request of the runtime over WebSocket with keepalive pings.

        The Copilot runtime chose HTTP although the model offered WebSocket, and the
        user's proxy cuts silent HTTP calls after about 30 s. MAE therefore sends the
        same request as ``response.create`` over WebSocket itself and hands the events
        back as the server-sent event stream the runtime expects. Returns
        ``(response, None)`` or ``(None, reason)`` when this request stays on HTTP.
        """
        model = self.session_models.get(ctx.session_id)
        if self.mode == "auto" and model is not None and self.catalogue.get(model) is False:
            return None, "not_offered"
        if self.mode == "auto" and self.fallback_reason:
            # Attribution (this model failed, another one did, unknown) stays with
            # http_selection_reason.
            return None, None
        body = await request.aread()
        try:
            payload = json.loads(body)
        except ValueError:
            return None, "request_not_json"
        if not isinstance(payload, dict) or payload.get("stream") is not True:
            # A non-streaming caller expects one JSON body, not an event stream.
            return None, "non_streaming_request"
        if payload.get("previous_response_id"):
            # A fresh socket cannot be assumed to continue a stored response chain.
            return None, "continuation_request"
        message = json.dumps(
            {
                "type": "response.create",
                **{k: v for k, v in payload.items() if k not in _BRIDGE_DROP_FIELDS},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        del payload, body
        if len(message.encode("utf-8")) > WS_BRIDGE_MAX_BYTES:
            return None, "request_too_large_for_websocket"
        parts = urlsplit(str(request.url))
        url = urlunsplit(("wss" if parts.scheme == "https" else "ws", *parts[1:]))
        headers = [
            (k, v)
            for k, v in request.headers.multi_items()
            if k.lower() not in _BRIDGE_SKIP_HEADERS
        ]
        bridge = _Bridge(self, ctx)
        try:
            first = await bridge.start(url, headers, message)
        except _BridgeUnavailable as unavailable:
            if self.mode == "websocket" or not unavailable.replayable:
                # Once response.create may have been accepted, resending it over HTTP
                # could run the same inference twice. The runtime retries the request
                # as a dropped stream; in auto mode that retry already goes over HTTP.
                raise _transport_error(unavailable.reason) from None
            return None, "websocket_failed"
        return (
            httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_BridgeStream(bridge, first),
                request=request,
            ),
            None,
        )

    def http_tick(self, request_id):
        now = time.monotonic()
        activity = self.http_activity.get(request_id)
        if activity is not None:
            activity.max_gap = max(activity.max_gap, now - activity.last_frame)
            activity.last_frame = now
            self.http["max_seconds_without_frames"] = max(
                self.http["max_seconds_without_frames"], activity.max_gap
            )
            return activity.max_gap

    def http_end(self, request_id, *, failed, completed_model_gap=None):
        self.http_tick(request_id)
        self.http_activity.pop(request_id, None)
        self.active_model_http.discard(request_id)
        self.publish_status()
        self.http["failures"] += int(failed)
        if not failed and completed_model_gap is not None:
            self.http["completed_model_request_max_gap_seconds"] = round(completed_model_gap, 3)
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
            self.session_models.clear()
            self.emit("client_closed")
            self.diagnostic_context = contextvars.Context()


class _HTTPStream(httpx.AsyncByteStream):
    def __init__(self, owner, stream, request_id, *, failed, successful_model, catalogue):
        self.owner, self.stream, self.request_id = owner, stream, request_id
        self.failed, self.catalogue, self.closed = failed, catalogue, False
        self.successful_model = successful_model
        self.completed_model_gap = None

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
        # Only normal EOF of a 2xx model response can confirm a surviving wire gap.
        if self.successful_model:
            self.completed_model_gap = self.owner.http_tick(self.request_id)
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
            completed_gap = None
            try:
                await self.stream.aclose()
                completed_gap = self.completed_model_gap
            except Exception as exc:
                self.failed = True
                raise _transport_error(_failure_reason(exc)) from None
            finally:
                self.owner.http_end(
                    self.request_id, failed=self.failed, completed_model_gap=completed_gap
                )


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


class _Keepalive:
    """Frame, ping and pong bookkeeping shared by every MAE WebSocket."""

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
            self.owner.publish_status()
            self.prove()
            # Retain a periodic checkpoint for exports taken during long silent calls.
            if self.pongs == 1 or self.pongs % 6 == 0:
                self.owner.emit("websocket_pong")


class _BridgeUnavailable(Exception):
    def __init__(self, reason, *, replayable):
        super().__init__(reason)
        self.reason = reason
        self.replayable = replayable


class _NoRedirectConnect(connect):
    """Never follow an upgrade redirect: the request may only reach the runtime's URL."""

    def process_redirect(self, exc):
        return exc


def _sse(message):
    """One WebSocket event as a server-sent event, as the HTTP Responses API streams it."""
    text = message.decode("utf-8") if isinstance(message, bytes) else message
    event = json.loads(text)
    kind = event.get("type") if isinstance(event, dict) else None
    if not isinstance(kind, str) or not kind or "\n" in kind or "\r" in kind:
        raise ValueError("Responses event without a valid type")
    if "\n" in text or "\r" in text:
        text = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return kind, event, (f"event: {kind}\ndata: " + text + "\n\n").encode("utf-8")


def _rate_limited(event):
    """Throttling is a provider answer for this request, not a transport problem."""
    error = event.get("error") if isinstance(event.get("error"), dict) else {}
    status = event.get("status", error.get("status"))
    code = str(error.get("code") or error.get("type") or "").casefold()
    return status == 429 or "rate_limit" in code or "too_many_requests" in code


class _Bridge(_Keepalive):
    """One runtime Responses request that MAE carries over WebSocket."""

    def __init__(self, owner, ctx):
        self.owner, self.ctx = owner, ctx
        self.started = self.last_frame = time.monotonic()
        self.pings = self.pongs = self.completed = 0
        self.proved = self.closing = self.interrupted = False
        self.socket = None

    async def start(self, url, headers, message):
        owner = self.owner
        owner.ws["attempts"] += 1
        try:
            proxy, source = await asyncio.to_thread(_proxy, url)
            _count(owner.ws["proxy_sources"], source)
            owner.emit("websocket_attempt", proxy_source=source, bridged=True)
            self.socket = await _NoRedirectConnect(
                url,
                additional_headers=headers,
                proxy=proxy,
                ping_interval=owner.ping_interval,
                ping_timeout=owner.ping_timeout,
                open_timeout=15,
                close_timeout=2,
                logger=_WS_LOG,
                create_connection=partial(_PingConnection, observer=self),
                max_size=WS_BRIDGE_MAX_EVENT_BYTES,
            )
        except Exception as exc:
            reason = _failure_reason(exc)
            status = getattr(getattr(exc, "response", None), "status_code", None)
            self.fail(reason, status if type(status) is int and 100 <= status <= 599 else None)
            # Nothing was sent: the request can go over HTTP unchanged.
            raise _BridgeUnavailable(reason, replayable=True) from None
        self.started = self.last_frame = time.monotonic()
        owner.ws["opened"] += 1
        owner.ws["bridged_requests"] += 1
        owner.sockets.add(self)
        owner.publish_status()
        owner.emit(
            "websocket_opened",
            proxy_source=source,
            ping_interval_seconds=owner.ping_interval,
            bridged=True,
        )
        try:
            await self.socket.send(message)
            first = await self.socket.recv()
            kind, event, chunk = _sse(first)
        except BaseException as exc:
            # Until the response stream owns the socket, this method closes it,
            # also when the runtime cancels the request.
            if not isinstance(exc, Exception):
                await self.close()
                raise
            reason = (
                "closed_before_first_frame"
                if isinstance(exc, ConnectionClosed)
                else "invalid_first_event"
            )
            await self.close(interrupted=True)
            self.fail(reason)
            raise _BridgeUnavailable(reason, replayable=False) from None
        if kind == "error" and not _rate_limited(event):
            # The server refused the request before working on it, so resending it
            # over HTTP cannot duplicate model work; a WebSocket mismatch looks the same.
            await self.close()
            self.fail("error_event")
            raise _BridgeUnavailable("error_event", replayable=True)
        return kind, chunk

    def fail(self, reason, status_code=None):
        self.owner.failed(
            reason, early=True, session_id=self.ctx.session_id, status_code=status_code
        )

    async def events(self, first):
        kind, chunk = first
        yield chunk
        if kind in _TERMINAL_EVENTS:
            self.terminal(kind)
            return
        try:
            async for message in self.socket:
                try:
                    kind, _event, chunk = _sse(message)
                except (ValueError, UnicodeError):
                    # Never forward a parser message; report a content-free protocol error.
                    self.interrupted = True
                    raise _transport_error("invalid_event") from None
                yield chunk
                if kind in _TERMINAL_EVENTS:
                    self.terminal(kind)
                    return
        except ConnectionClosed:
            pass
        if not self.closing:
            # Closed mid-answer: the runtime retries the request as a dropped stream.
            self.interrupted = True
            raise _transport_error("stream_interrupted")

    def terminal(self, kind):
        if kind == "response.completed":
            self.completed += 1
            self.owner.ws["responses_completed"] += 1
            self.prove()
            self.owner.emit("websocket_response_completed", bridged=True)

    async def close(self, *, interrupted=False):
        if self.closing:
            return
        self.closing = True
        self.interrupted |= interrupted
        try:
            if self.socket is not None:
                await self.socket.close()
        finally:
            self.frame()
            self.owner.sockets.discard(self)
            self.owner.publish_status()
            if self.socket is not None:
                # The response outcome decides, not only the close code.
                abnormal = self.interrupted or self.socket.close_code not in (
                    1000,
                    1001,
                    1005,
                    None,
                )
                self.owner.ws["closed_abnormally"] += int(abnormal)
                self.owner.emit(
                    "websocket_closed",
                    code=self.socket.close_code,
                    abnormal=abnormal,
                    seconds_open=round(time.monotonic() - self.started, 3),
                    pings_sent=self.pings,
                    pongs_received=self.pongs,
                    bridged=True,
                )

    async def aclose(self):
        await self.close()


class _BridgeStream(httpx.AsyncByteStream):
    def __init__(self, bridge, first):
        self.bridge, self.first = bridge, first

    async def __aiter__(self):
        try:
            async for chunk in self.bridge.events(self.first):
                yield chunk
        finally:
            await self.bridge.close()

    async def aclose(self):
        await self.bridge.close()


class _WebSocket(CopilotWebSocketHandler, _Keepalive):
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
        owner.native_websocket_attempts += 1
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
            self.socket = await _NoRedirectConnect(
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
                session_id=self.context.session_id,
                status_code=status if type(status) is int and 100 <= status <= 599 else None,
            )
            raise _transport_error(reason) from None
        self.started = self.last_frame = time.monotonic()
        owner.ws["opened"] += 1
        owner.sockets.add(self)
        owner.publish_status()
        owner.emit(
            "websocket_opened", proxy_source=source, ping_interval_seconds=owner.ping_interval
        )
        self.reader = asyncio.create_task(self.receive())

    async def send_request_message(self, data):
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
            self.owner.failed(reason, early=not self.received, session_id=self.context.session_id)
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
            self.owner.publish_status()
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
