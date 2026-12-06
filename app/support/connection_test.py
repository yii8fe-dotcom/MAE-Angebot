"""One synthetic model call per transport, with timings from public SDK events."""

import asyncio
import json
import math
import random
import re
import time
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from statistics import median
from uuid import uuid4

from app.adapters.outbound.copilot.copilot_adapter import new_client, start_client, stop_client
from app.adapters.outbound.copilot.copilot_models import (
    available_models,
    model_choice,
    validate_options,
)
from app.adapters.outbound.copilot.model_transport import transport_report
from app.application.analysis.tasks.structured_tasks import isolated_json_call
from app.application.analysis.tasks.task_failures import provider_failure_reason
from app.domain.model_policy import task_timeout
from app.infrastructure.diagnostics import diagnostics
from app.infrastructure.diagnostics.diagnostic_errors import (
    safe_technical_identifier,
    technical_message,
)
from app.infrastructure.probe_deadline import CLEANUP_SECONDS, STARTUP_SECONDS, deadline

THRESHOLD = 40
LABEL = {"http": "HTTP", "websocket": "WebSocket"}
SCHEMA = {
    "type": "object",
    "properties": {"cost": {"type": "integer"}},
    "required": ["cost"],
    "additionalProperties": False,
}
REASONS = {
    "auth": "Anmeldung abgelehnt",
    "proxy_auth": "Proxy verlangt eine Anmeldung",
    "quota": "Copilot-Kontingent erschöpft",
    "request_timeout": "Zeitüberschreitung",
    "request_throttled": "Anfragelimit erreicht",
    "request_unavailable": "Dienst nicht verfügbar",
    "tls_validation": "Zertifikat abgelehnt",
    "runtime_exit": "Copilot-Laufzeit beendet",
    "transport_interrupted": "Verbindung unterbrochen",
    "model_unavailable": "Modell nicht verfügbar",
    "options_unavailable": "Modelloptionen nicht verfügbar",
    "transport_unavailable": "Transportsteuerung nicht verfügbar",
    "invalid_answer": "unerwartetes Antwortformat",
    "unknown_provider_failure": "unbekannter Anbieterfehler",
}
WS_REASONS = {
    "proxy_error": "Proxyfehler",
    "proxy_rejected": "Proxy hat den Aufbau abgelehnt",
    "upgrade_rejected": "WebSocket-Upgrade abgelehnt",
    "handshake_error": "Handshake fehlgeschlagen",
    "abrupt_tls_close": "TLS-Verbindung unerwartet beendet",
    "tls_error": "TLS-Fehler",
    "certificate_verification": "Zertifikat abgelehnt",
    "connection_reset": "Verbindung zurückgesetzt",
    "stream_interrupted": "Datenstrom unterbrochen",
    "dns_error": "Namensauflösung fehlgeschlagen",
    "connection_refused": "Verbindung verweigert",
    "connection_error": "Verbindungsfehler",
    "timeout": "Zeitüberschreitung",
    "error_event": "Fehlerantwort statt Antwortbeginn",
    "closed_before_first_frame": "vor der ersten Antwort geschlossen",
    "invalid_first_event": "ungültige erste Antwort",
}


class TestIssue(Exception):
    pass


# A test proves something only if the model stays silent for more than 40 s.
# Reasoning is silent until the first output (no summary deltas on Copilot), and
# a 48-step chain was solved in seconds. 300 dependent lookups in a shuffled
# table need minutes of reasoning while input and answer stay small.
CHAIN_STEPS = 300
EFFORT_PREFERENCE = ("high", "xhigh", "max", "medium")


def probe_options(model, options):
    """Use high reasoning effort where offered; the user's choice may be too quick."""
    supported = model_choice(model)["supported_reasoning_efforts"]
    effort = next((e for e in EFFORT_PREFERENCE if e in supported), options["reasoning_effort"])
    return {**options, "reasoning_effort": effort}


def synthetic_prompt():
    # A fresh permutation of equal length avoids a cached prefix on the second leg.
    # 1,000 three-column rows cost roughly 6k input tokens.
    rng = random.Random(uuid4().int)
    chain = list(range(1000))
    rng.shuffle(chain)
    rows = [
        f"{key:03} {following:03} {rng.randrange(100, 1000)}"
        for key, following in zip(chain, chain[1:] + chain[:1], strict=True)
    ]
    rng.shuffle(rows)
    return (
        "Synthetic connection test that deliberately takes a long time. "
        f"Start at key {chain[0]:03}. Each row lists a key, the next key and a cost. "
        f"Visit exactly {CHAIN_STEPS} rows, following the next key each time, and add the "
        f"costs of those {CHAIN_STEPS} rows, including the starting row. Look up every row; "
        "do not estimate, sample or stop early. Keep the working tally internal, then "
        "verify the step count and the total before emitting any output. "
        'Return only {"cost": integer}. No tools or progress messages.\n' + "\n".join(rows)
    )


@dataclass
class Result:
    transport: str
    success: bool = False
    total_seconds: float = 0
    first_sdk_event_seconds: float | None = None
    first_content_seconds: float | None = None
    longest_silence_seconds: float = 0
    delivered_silence_seconds: float = 0
    drop_silences_seconds: list[float | None] = field(default_factory=list)
    call_failures_by_kind: dict[str, int] = field(default_factory=dict)
    provider_failure_reason: str | None = None
    transport_report: dict = field(default_factory=dict)
    cleanup_failed: bool = False
    verdict: str = ""

    def snapshot(self):
        return {**asdict(self), "drops": len(self.drop_silences_seconds)}


class ObservedClient:
    """Add a timing observer to the session created by isolated_json_call."""

    def __init__(self, client, result, clock):
        self.client, self.result, self.clock = client, result, clock
        self.started = clock()
        self.last_activity = None
        self.attempt_max = 0
        self.dispatched = False

    def __getattr__(self, name):
        # Preserve the SDK client's transport and session configuration hooks.
        return getattr(self.client, name)

    def gap(self, now):
        if self.last_activity is None:
            return None
        return now - self.last_activity

    def observe(self, event):
        now, result = self.clock(), self.result
        name = getattr(event.type, "value", event.type)
        if result.first_sdk_event_seconds is None:
            result.first_sdk_event_seconds = now - self.started
        if name == "model.call_start":
            self.dispatched = True
            self.last_activity, self.attempt_max = now, 0
            return
        data = event.data
        if name == "model.call_failure":
            gap = self.gap(now)
            duration = getattr(data, "duration", None)
            if isinstance(duration, timedelta) and duration.total_seconds() >= 0:
                # A retry can fail without its own call_start. Its SDK duration
                # excludes backoff and bounds the silence since the last output.
                seconds = min(duration.total_seconds(), now - self.started)
                gap = seconds if gap is None else min(gap, seconds)
            kind = getattr(data, "failure_kind", None)
            kind = getattr(kind, "value", kind)
            kind = kind if kind in ("api", "transport") else "unknown"
            result.call_failures_by_kind[kind] = result.call_failures_by_kind.get(kind, 0) + 1
            if kind == "transport":
                result.drop_silences_seconds.append(gap)
            result.longest_silence_seconds = max(result.longest_silence_seconds, gap or 0)
            self.last_activity, self.attempt_max = None, 0
            return
        if name == "assistant.turn_retry":
            self.last_activity, self.attempt_max = None, 0
            return
        if name == "model.call_finished":
            outcome = getattr(data, "outcome", None)
            if getattr(outcome, "value", outcome) == "success":
                # Some SDKs signal completion before delivering the final message.
                self.note_activity(now)
            self.last_activity = None
            return
        if name not in (
            "assistant.reasoning",
            "assistant.reasoning_delta",
            "assistant.message",
            "assistant.message_start",
            "assistant.message_delta",
            "assistant.streaming_delta",
            "assistant.tool_call_delta",
            "assistant.server_tool_progress",
            "assistant.intent",
            "assistant.usage",
        ):
            return
        if (
            name.startswith("assistant.message")
            and (getattr(data, "content", None) or getattr(data, "delta_content", None))
            and result.first_content_seconds is None
        ):
            result.first_content_seconds = now - self.started
        if self.last_activity is None and name in (
            "assistant.reasoning_delta",
            "assistant.message_start",
            "assistant.message_delta",
            "assistant.streaming_delta",
        ):
            # A native reconnect need not emit another model.call_start. From the
            # first new delta onward the gaps are observable again.
            self.last_activity = now
        self.note_activity(now)
        if name == "assistant.message":
            self.last_activity = None

    def note_activity(self, now):
        if self.last_activity is not None:
            self.attempt_max = max(self.attempt_max, now - self.last_activity)
            self.result.longest_silence_seconds = max(
                self.result.longest_silence_seconds, self.attempt_max
            )
            self.last_activity = now

    async def create_session(self, *, on_event, **kwargs):
        def observed(event):
            self.observe(event)
            on_event(event)

        return await self.client.create_session(on_event=observed, **kwargs)


def _report_label(value):
    if not isinstance(value, str):
        return None
    if (
        value in WS_REASONS
        or value
        in {
            "auto",
            "http",
            "websocket",
            "proxy_rejected",
            "websocket_blocked",
            "not_advertised",
            "not_attempted",
            "fallback_to_http",
            "upgrade_rejected",
            "http_forced",
            "websocket_failed_fell_back_to_http",
            "websocket_used",
            "websocket_not_offered_by_model",
            "catalogue_metadata",
            "endpoint_metadata_unavailable",
            "runtime_selected_websocket",
            "mixed_or_unknown_models",
            "not_offered",
            "runtime_selected_http_despite_offer",
            "runtime_selected_http_without_endpoint_metadata",
            "websocket_failed",
            "other_model_websocket_failed",
            "fallback_attribution_unknown",
            "env",
            "system",
            "non_streaming_request",
            "continuation_request",
            "request_too_large_for_websocket",
            "request_not_json",
            "bypass",
            "none",
            "unavailable",
            "unknown",
        }
        or re.fullmatch(r"(?:http|upgrade)[_ -][45][0-9]{2}", value)
    ):
        return value
    return safe_technical_identifier(value) or technical_message(value)["text"] or "unbekannt"


def _public_report(report):
    """Only the P3 counters, booleans and safe technical reasons enter state and export."""

    def section(name, numbers, groups):
        source = report[name]
        safe = {}
        for key in numbers:
            value = source.get(key)
            if type(value) in (int, float, bool) and math.isfinite(value) and value >= 0:
                safe[key] = value
            elif (
                key in ("max_seconds_without_frames", "completed_model_request_max_gap_seconds")
                and key in source
            ):
                safe[key] = None
        for key in groups:
            values = source.get(key)
            if isinstance(values, dict):
                safe[key] = {
                    _report_label(k): n
                    for k, n in values.items()
                    if isinstance(k, str) and type(n) is int
                }
            elif isinstance(values, list):
                safe[key] = [_report_label(v) for v in values if isinstance(v, str)]
        return safe

    labels = ("mode", "model_offer_basis", "fallback_reason", "verdict")
    safe = {k: _report_label(report[k]) for k in labels if k in report}
    offered = report.get("model_advertises_websocket")
    safe["model_advertises_websocket"] = offered if type(offered) is bool else None
    safe["fallback_to_http"] = report.get("fallback_to_http") is True
    safe["keepalive_confirmed"] = report.get("keepalive_confirmed") is True
    safe["http"] = section(
        "http",
        (
            "requests",
            "failures",
            "model_requests",
            "model_requests_after_fallback",
            "completed_model_request_max_gap_seconds",
            "max_seconds_without_frames",
        ),
        ("selection_reasons", "proxy_sources"),
    )
    safe["websocket"] = section(
        "websocket",
        (
            "attempts",
            "opened",
            "failed",
            "pings_sent",
            "pongs_received",
            "max_seconds_without_frames",
            "closed_abnormally",
            "responses_completed",
            "connections_with_pong_and_completion",
            "bridged_requests",
        ),
        ("failure_reasons", "proxy_sources"),
    )
    return safe


def describe(result, observer):
    report = result.transport_report
    ws = report.get("websocket", {})
    name = LABEL[result.transport]
    reason = REASONS.get(result.provider_failure_reason)
    http = report.get("http", {})
    if result.transport == "websocket":
        if report.get("model_advertises_websocket") is False and not ws.get("attempts"):
            return "Das Modell bietet WebSocket nicht an."
        if ws.get("failed") and not ws.get("opened"):
            reasons = ws.get("failure_reasons") or []
            why = next(iter(reasons), None) or report.get("fallback_reason") or reason
            why = WS_REASONS.get(why, why)
            detail = f" ({why})." if why else "."
            if report.get("fallback_to_http") and result.success:
                detail += " Die Antwort kam über HTTP."
            return "WebSocket-Verbindungsaufbau blockiert" + detail
        if report.get("fallback_to_http") or http.get("model_requests"):
            return "WebSocket wechselte auf HTTP. Der WebSocket-Test ist nicht aussagekräftig."
    if not result.success:
        if (
            observer
            and (observer.dispatched or result.drop_silences_seconds)
            and (
                result.provider_failure_reason == "transport_interrupted"
                or (
                    result.drop_silences_seconds
                    and result.provider_failure_reason == "unknown_provider_failure"
                )
            )
        ):
            gaps = [g for g in result.drop_silences_seconds if g is not None]
            when = f" nach etwa {median(gaps):.0f} s Funkstille" if gaps else ""
            return f"{name} wurde{when} getrennt."
        return f"{name}: {reason or 'Test fehlgeschlagen'}."
    observed = (
        ws.get("opened")
        if result.transport == "websocket"
        else http.get("model_requests", http.get("requests"))
    )
    if not observed:
        return f"{name} ist nicht aussagekräftig. Der verwendete Transport wurde nicht bestätigt."
    attempts = (
        ws.get("opened", 0) if result.transport == "websocket" else http.get("model_requests", 0)
    )
    if attempts > sum(result.call_failures_by_kind.values()) + 1:
        return f"{name} ist nicht aussagekräftig. Die gemessene Pause umfasst mehrere Transportversuche."
    silence = result.delivered_silence_seconds
    if result.transport == "http":
        # Protocol keepalives can be invisible to the SDK observer.
        wire_gap = http.get("completed_model_request_max_gap_seconds")
        if wire_gap is None:
            return "HTTP ist nicht aussagekräftig. Für die erfolgreiche Modellanfrage fehlt die Messung der Funkstille."
        silence = min(silence, wire_gap)
    if silence < THRESHOLD:
        return (
            f"{name} ist nicht aussagekräftig. Längste Funkstille im erfolgreichen Versuch "
            f"{silence:.1f} s."
        )
    ping = (
        " mit Ping" if result.transport == "websocket" and report.get("keepalive_confirmed") else ""
    )
    retry = " nach Wiederholung" if result.call_failures_by_kind else ""
    return f"{name}{ping} hielt{retry} {silence:.0f} s Funkstille aus."


class ConnectionTest:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.task = None
        self.phase = "idle"
        self.current = self.started = None
        self.transport_started = None
        self.elapsed = 0
        self.results = {}
        self.verdict = ""

    def snapshot(self):
        now = self.clock()
        elapsed = now - self.started if self.phase == "running" else self.elapsed
        results = {k: v.snapshot() for k, v in self.results.items()}
        if self.current in results:
            results[self.current]["total_seconds"] = now - self.transport_started
        return {
            "phase": self.phase,
            "current_transport": self.current,
            "elapsed_seconds": int(elapsed),
            "results": results,
            "verdict": self.verdict,
        }

    def start(self, directory, project_id, model, options):
        # POST and GET execute on the FastAPI event loop; admission has no await.
        if self.task is not None and not self.task.done():
            return False
        self.phase, self.current, self.started = "running", "http", self.clock()
        self.results, self.verdict = {}, ""
        self.task = asyncio.create_task(self._run(directory, project_id, model, options))
        return True

    async def shutdown(self):
        if self.task is not None and not self.task.done():
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            if self.phase == "running":  # Task cancelled before its first turn.
                self.phase, self.current, self.verdict = (
                    "failed",
                    None,
                    "Der Verbindungstest wurde unterbrochen.",
                )

    async def _run(self, directory, project_id, model, options):
        try:
            with diagnostics.diagnostic_run(
                directory, project_id, str(uuid4()), stage="connection_test"
            ):
                for transport in LABEL:
                    self.current = transport
                    self.transport_started = self.clock()
                    result = self.results[transport] = Result(transport)
                    with diagnostics.diagnostic_context(phase=transport):
                        model = await self._measure(result, model, options)
                    diagnostics.runtime_event(
                        "connection_test.transport_result", {"result": result.snapshot()}
                    )
                self.verdict = " ".join(r.verdict for r in self.results.values())
                longest = max(r.longest_silence_seconds for r in self.results.values())
                if longest < THRESHOLD and not all(r.success for r in self.results.values()):
                    self.verdict += f" Für 40 s Funkstille nicht aussagekräftig (längste Messung {longest:.1f} s)."
                diagnostics.runtime_event("connection_test.verdict", {"verdict": self.verdict})
                diagnostics.record(
                    "run.result",
                    status="completed"
                    if all(r.success and not r.cleanup_failed for r in self.results.values())
                    else "completed_with_warnings",
                )
            self.phase = "completed"
        except Exception:  # noqa: BLE001 — unexpected failures still terminate the live state
            # diagnostic_run already captured the unexpected error without raw SDK payloads.
            self.phase = "failed"
        finally:
            if self.phase != "completed":
                self.phase, self.verdict = "failed", "Der Verbindungstest wurde unterbrochen."
            self.elapsed, self.current = self.clock() - self.started, None

    async def _measure(self, result, model, options):
        start = self.clock()
        client = observer = None
        try:
            async with asyncio.timeout(STARTUP_SECONDS):
                client = new_client(transport=result.transport)
                await start_client(client)
                catalogue = await available_models(client)
                if not model:
                    model = "auto" if "auto" in catalogue else next(iter(catalogue), None)
                if model not in catalogue:
                    raise TestIssue("model_unavailable")
                options = probe_options(catalogue[model], options)
                try:
                    validate_options(catalogue[model], options)
                except ValueError:
                    raise TestIssue("options_unavailable") from None
            prompt = synthetic_prompt()
            observer = ObservedClient(client, result, self.clock)
            async with asyncio.timeout(
                task_timeout(options["reasoning_effort"], task="connection_test")
            ):
                answer = await isolated_json_call(
                    observer, model, "connection_test", {}, prompt, SCHEMA, **options
                )
            try:
                parsed = json.loads(answer)
                valid = (
                    isinstance(parsed, dict)
                    and parsed.keys() == {"cost"}
                    and type(parsed["cost"]) is int
                )
            except (ValueError, TypeError):
                valid = False
            if not valid:
                raise TestIssue("invalid_answer")
            result.success = True
            result.delivered_silence_seconds = observer.attempt_max
        except TestIssue as exc:
            result.provider_failure_reason = exc.args[0]
        except Exception as exc:  # noqa: BLE001 — raw SDK errors must not enter public state
            result.provider_failure_reason = provider_failure_reason(exc)
        finally:
            if client is not None:
                try:
                    result.transport_report = _public_report(transport_report(client))
                except Exception:  # noqa: BLE001 — optional telemetry must not prevent cleanup
                    diagnostics.record("connection_test.report_unavailable", phase=result.transport)
                try:
                    cleanup_task = asyncio.create_task(
                        deadline(
                            stop_client(client),
                            CLEANUP_SECONDS,
                            "connection_test_cleanup",
                            cleanup=True,
                        )
                    )
                    try:
                        await asyncio.shield(cleanup_task)
                    except asyncio.CancelledError:
                        with suppress(Exception):
                            await cleanup_task
                        raise
                except Exception:  # noqa: BLE001 — record incomplete cleanup and run the other leg
                    result.cleanup_failed = True
            result.total_seconds = self.clock() - start
        result.verdict = describe(result, observer)
        return model


connection_test = ConnectionTest()
