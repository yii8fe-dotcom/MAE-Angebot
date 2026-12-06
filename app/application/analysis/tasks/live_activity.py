"""Live-Protokoll eines laufenden Analyselaufs für die Fortschrittsanzeige.

Nur für die lokale Oberfläche: Modellantworten und Überlegungen bleiben im
Arbeitsspeicher dieses Prozesses. Sie werden weder gespeichert noch in den
Diagnose-Export übernommen. Fehler in dieser Anzeige dürfen den Lauf nie stören.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import threading
import time
from collections import Counter, OrderedDict, deque
from contextlib import contextmanager, suppress
from uuid import uuid4

from app.infrastructure.diagnostics import diagnostics

MAX_EVENTS = 400
MAX_FEEDS = 8
TEXT_LIMIT = 6000
TAIL_LIMIT = 700
MESSAGE_LIMIT = 400

STAGE_LABELS = {
    "reading": "Dokumentbilder erfassen",
    "document_structuring": "Dokumente gliedern",
    "reference_extraction": "Anforderungen erfassen",
    "requirement_deduplication": "Dopplungen zusammenführen",
    "criterion_mapping": "Kriterien zuordnen",
    "mapping": "Referenzanforderungen und Kriterien zuordnen",
    "indexing": "Angebotsaussagen erschließen",
    "comparison_planning": "Vergleichspakete planen",
    "comparison": "Angebote vergleichen",
    "comparing": "Angebote vergleichen",
    "reviewing": "Kriterien bewerten",
}

KIND_LABELS = {
    "vision": "Seite lesen",
    "word_image": "Bild lesen",
    "document_structuring": "Dokument gliedern",
    "document_structure_boundary": "Abschnittsgrenze prüfen",
    "reference": "Anforderungen erfassen",
    "reference_context": "Referenzkontext erfassen",
    "requirement_deduplication": "Dopplungen prüfen",
    "mapping": "Kriterien zuordnen",
    "mapping_correction": "Zuordnung korrigieren",
    "citation_correction": "Zitate korrigieren",
    "claim_extraction": "Angebotsaussagen erfassen",
    "claim_routing": "Aussagen zuordnen",
    "condition_planning": "Bedingungen planen",
    "offer_part_plan": "Angebot gliedern",
    "offer_element_subdivision": "Angebotselement aufteilen",
    "comparison": "Anforderung vergleichen",
    "comparison_batch": "Anforderungspaket vergleichen",
    "comparison_batch_correction": "Paketvergleich korrigieren",
    "comparison_part": "Angebotsteil vergleichen",
    "comparison_part_correction": "Teilvergleich korrigieren",
    "comparison_resolution": "Teilurteile zusammenführen",
    "comparison_part_resolution": "Teilurteile zusammenführen",
    "criterion_evidence": "Kriterienbelege sammeln",
    "criterion_part_evidence": "Teilbelege sammeln",
    "criterion_scoring": "Kriterium bewerten",
    "positive_safety": "Positivurteile gegenprüfen",
}

_feeds: dict[str, LiveFeed] = {}
_registry_lock = threading.Lock()
_current: contextvars.ContextVar[LiveFeed | None] = contextvars.ContextVar(
    "live_feed", default=None
)


def _now():
    return int(time.time() * 1000)


def _number(value):
    return f"{value:,}".replace(",", ".")


def _size(byte_count):
    if not isinstance(byte_count, int) or byte_count <= 0:
        return None
    if byte_count >= 1_000_000:
        return f"{byte_count / 1_000_000:.1f} MB".replace(".", ",")
    return f"{max(1, round(byte_count / 1000))} KB"


def _clip(text, limit):
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + " …"


def _readable(content):
    """Show JSON answers indented; never alter the answer used by the pipeline."""
    try:
        return json.dumps(json.loads(content), ensure_ascii=False, indent=1)
    except (TypeError, ValueError):
        return content


def _safe_text(value):
    """Only the sanitized technical phrases the diagnostics would keep.

    Raw SDK and HTTP error texts can contain headers or tokens; the live view
    never shows them verbatim.
    """
    from app.infrastructure.diagnostics.diagnostic_errors import technical_message

    text = technical_message(value).get("text") if isinstance(value, str) else None
    return _clip(text, MESSAGE_LIMIT) if text else None


def _error_text(error):
    """Application messages are ours; anything else is reduced to safe phrases."""
    from app.application.analysis.tasks.structured_tasks import (
        IncompleteTaskError,
        ProviderTaskError,
        TaskValidationError,
    )
    from app.infrastructure.budgeting import BudgetExceededError

    own = (TaskValidationError, IncompleteTaskError, BudgetExceededError, ProviderTaskError)
    if isinstance(error, own):
        return _clip(str(error), MESSAGE_LIMIT)
    return _safe_text(str(error))


def kind_label(kind):
    if not kind:
        return None
    return KIND_LABELS.get(kind) or kind.replace("_", " ").capitalize()


def stage_label(stage):
    if not stage:
        return None
    return STAGE_LABELS.get(stage) or stage.replace("_", " ").capitalize()


def _event_name(event):
    raw = getattr(event, "type", None)
    return getattr(raw, "value", raw)


class LiveCall:
    def __init__(self, feed, label, target, input_bytes):
        self.id = uuid4().hex[:12]
        self.feed = feed
        self.label = label
        self.target = target
        self.input_bytes = input_bytes
        self.started = _now()
        self.attempt_started = self.started
        self.last_event = self.started
        self.phase = "waiting"
        self.model_calls = 0
        self.drops = 0
        self.reasoning_chars = 0
        self.answer_chars = 0
        self.reasoning_tail = ""
        self.answer_tail = ""
        self.usage = Counter()
        self.done = False

    def view(self):
        return {
            "id": self.id,
            "label": self.label,
            "target": self.target,
            "input": _size(self.input_bytes),
            "started_at": self.started,
            "attempt_started_at": self.attempt_started,
            "last_event_at": self.last_event,
            "phase": self.phase,
            "attempt": max(1, self.model_calls),
            "drops": self.drops,
            "reasoning_chars": self.reasoning_chars,
            "answer_chars": self.answer_chars,
            "reasoning_tail": self.reasoning_tail,
            "answer_tail": self.answer_tail,
        }

    def on_sdk_event(self, event):
        with suppress(Exception):  # the live view never disturbs the run
            self._on_sdk_event(_event_name(event), getattr(event, "data", None))

    def _on_sdk_event(self, name, data):
        feed = self.feed
        with feed.lock:
            now = _now()
            self.last_event = feed.last_activity = now
            if name == "model.call_start":
                self.model_calls += 1
                if self.model_calls > 1:
                    self.attempt_started = now
                return
            if name == "assistant.reasoning_delta":
                delta = getattr(data, "delta_content", None) or ""
                self.phase = "reasoning"
                self.reasoning_chars += len(delta)
                self.reasoning_tail = (self.reasoning_tail + delta)[-TAIL_LIMIT:]
                return
            if name == "assistant.message_delta":
                delta = getattr(data, "delta_content", None) or ""
                self.phase = "answering"
                self.answer_chars += len(delta)
                self.answer_tail = (self.answer_tail + delta)[-TAIL_LIMIT:]
                return
            if name == "assistant.usage":
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "reasoning_tokens",
                    "cache_read_tokens",
                ):
                    value = getattr(data, key, None)
                    if type(value) is int and value >= 0:
                        self.usage[key] += value
                return
        if name == "assistant.reasoning":
            content = getattr(data, "content", None)
            if isinstance(content, str) and content.strip():
                feed.add("info", "Überlegung des Modells", call=self, text=content)
            return
        if name == "model.call_failure":
            with feed.lock:
                now = _now()
                seconds = round((now - self.attempt_started) / 1000)
                self.drops += 1
                self.attempt_started = now
                self.phase = "waiting"
                self.reasoning_chars = self.answer_chars = 0
                self.reasoning_tail = self.answer_tail = ""
                feed.counters["drops"] += 1
            message = getattr(data, "error_message", None)
            feed.add(
                "warning",
                f"Verbindung zum Modell nach {seconds} s unterbrochen",
                "Copilot wiederholt die Anfrage automatisch."
                + (f" Ursache: {cause}" if (cause := _safe_text(message)) else ""),
                call=self,
            )

    def answer(self, content):
        # Later validation failures belong to the pipeline, not to this delivery.
        self.done = True
        with suppress(Exception):
            seconds = round((_now() - self.started) / 1000)
            parts = [f"nach {seconds} s", f"{_number(len(content))} Zeichen"]
            if self.usage["output_tokens"]:
                parts.append(f"{_number(self.usage['output_tokens'])} Ausgabe-Token")
            if self.usage["input_tokens"]:
                parts.append(f"{_number(self.usage['input_tokens'])} Eingabe-Token")
            with self.feed.lock:
                self.feed.counters["answers"] += 1
            self.feed.add(
                "success" if content.strip() else "warning",
                "Antwort erhalten" if content.strip() else "Leere Antwort erhalten",
                " · ".join(parts),
                call=self,
                text=_readable(content),
            )

    def failed(self, error):
        with suppress(Exception):
            from app.infrastructure.work_pool import PauseRequested

            if isinstance(error, (asyncio.CancelledError, PauseRequested)):
                self.feed.add("info", "Modellaufruf abgebrochen", call=self)
                return
            from app.adapters.outbound.copilot.copilot_adapter import friendly_error

            seconds = round((_now() - self.started) / 1000)
            with self.feed.lock:
                self.feed.counters["failures"] += 1
            self.feed.add(
                "error",
                f"Modellaufruf nach {seconds} s fehlgeschlagen",
                friendly_error(error),
                call=self,
                text=_safe_text(str(error)),
            )


class _NoCall:
    def on_sdk_event(self, _event):
        pass

    def answer(self, _content):
        pass


NO_CALL = _NoCall()


class LiveFeed:
    def __init__(self, project):
        self.project = project
        self.run_id = getattr(project.run, "id", None)
        self.lock = threading.RLock()
        self.events = deque(maxlen=MAX_EVENTS)
        self.calls: dict[str, LiveCall] = {}
        self.counters = Counter()
        self.seq = 0
        self.started = self.last_activity = _now()
        self.finished = None
        self.stage = None
        self.run_stage = None
        # Later pipeline decisions name the same document or supplier as the call.
        self.job_targets = OrderedDict()
        self.client = None
        self.websocket_announced = False
        self.ping_interval = None

    def add(self, level, title, detail=None, *, call=None, label=None, target=None, text=None):
        with self.lock:
            self.seq += 1
            event = {"seq": self.seq, "at": _now(), "level": level, "title": title}
            label = label or (call.label if call else None)
            target = target or (call.target if call else None)
            for key, value in (("label", label), ("target", target), ("detail", detail)):
                if value:
                    event[key] = value
            if call is not None:
                event["call_id"] = call.id
            if isinstance(text, str) and text.strip():
                event["text"] = _clip(text, TEXT_LIMIT)
                event["text_length"] = len(text)
            self.events.append(event)
            self.last_activity = event["at"]

    def describe(self, metadata):
        """Name the document, page or supplier a call works on, where known."""
        try:
            project = self.project
            documents = {d.id: d.name for d in project.documents}
            document = metadata.get("document_id")
            if not document and metadata.get("stage") in ("reading", "document_structuring"):
                document = project.run.current_document
            parts = []
            if document in documents:
                parts.append(documents[document])
            if metadata.get("page_number"):
                parts.append(f"Seite {metadata['page_number']}")
            supplier = metadata.get("supplier_id")
            if supplier:
                names = {s.id: s.name for s in project.suppliers}
                parts.append(names.get(supplier, supplier))
            requirements = metadata.get("requirement_ids") or []
            if requirements:
                shown = ", ".join(requirements[:3])
                more = len(requirements) - 3
                parts.append(shown + (f" und {more} weitere" if more > 0 else ""))
            if not parts and isinstance(metadata.get("pool_item_index"), int):
                parts.append(f"Paket {metadata['pool_item_index'] + 1}")
            return " · ".join(parts) or None
        except Exception:  # noqa: BLE001
            return None

    def enter_stage(self, stage):
        label = stage_label(stage)
        with self.lock:
            if not label or label == self.stage:
                return
            self.stage = label
        self.add("stage", "Phase: " + label)

    def sync_stage(self):
        """Some stages only set `run.stage`; announce them when work starts there."""
        try:
            stage = self.project.run.stage
        except Exception:  # noqa: BLE001
            return
        if stage != self.run_stage:
            self.run_stage = stage
            if stage in ("comparing", "reviewing", "mapping", "indexing"):
                self.enter_stage(stage)

    def start_call(self, kind, metadata, input_bytes):
        if metadata.get("stage"):
            self.enter_stage(metadata["stage"])
        else:
            self.sync_stage()
        call = LiveCall(
            self, kind_label(kind) or "Modellaufruf", self.describe(metadata), input_bytes
        )
        with self.lock:
            self.calls[call.id] = call
            self.counters["calls"] += 1
            job = metadata.get("job_id")
            if job:
                self.job_targets[job] = (call.label, call.target)
                self.job_targets.move_to_end(job)
                while len(self.job_targets) > 256:
                    self.job_targets.popitem(last=False)
        size = _size(input_bytes)
        self.add("request", "Anfrage an das Modell gesendet", size and f"Umfang {size}", call=call)
        return call

    def end_call(self, call):
        with self.lock:
            self.calls.pop(call.id, None)
            self.last_activity = _now()

    def observe(self, name, metadata):
        """Translate selected pipeline events into readable live entries."""
        kind = metadata.get("kind")
        with self.lock:
            known = self.job_targets.get(metadata.get("job_id"))
        if known:
            label, target = known
        else:
            label = kind_label(kind) if kind in KIND_LABELS or metadata.get("job_id") else None
            target = self.describe(metadata) if label else None
        if name in ("pipeline.stage_started", "stage.changed"):
            self.enter_stage(metadata.get("stage"))
            return
        self.sync_stage()
        if name == "pipeline.stage_completed":
            stage = metadata.get("stage")
            reused = metadata.get("disposition") == "cache_reused"
            self.add(
                "info",
                "Phase aus gespeicherten Ergebnissen übernommen"
                if reused
                else "Phase abgeschlossen",
                label=stage_label(stage),
            )
        elif name == "job.completed":
            with self.lock:
                self.counters["accepted"] += 1
            self.add("success", "Antwort geprüft und übernommen", label=label, target=target)
        elif name == "job.error":
            self._job_error(metadata.get("error"), label, target)
        elif name == "retry.scheduled":
            delay = metadata.get("delay_seconds")
            self.add(
                "info",
                "Neuer Versuch"
                + (f" in {delay:.0f} s" if isinstance(delay, (int, float)) and delay >= 1 else ""),
                label=label,
                target=target,
            )
        elif name == "failure.pool_item_deferred":
            self.add(
                "warning",
                "Arbeitspaket zurückgestellt",
                "Der Lauf geht weiter. Beim Fortsetzen wird das Paket erneut versucht.",
                label=label,
                target=target,
            )
        elif name == "timeout.observed":
            self.add(
                "warning", "Zeitlimit für die Modellantwort erreicht", label=label, target=target
            )
        elif name == "job.lifecycle" and metadata.get("disposition") == "cache_reused":
            with self.lock:
                self.counters["reused"] += 1
                self.last_activity = _now()
        elif name == "pool.paused":
            self.add("info", "Pausiert")
        elif name == "document_structure.retry_missing_plans":
            count = metadata.get("document_count")
            self.add(
                "warning",
                "Gliederung wird sofort erneut versucht",
                (
                    "1 Dokument ist noch nicht gegliedert."
                    if count == 1
                    else f"{count} Dokumente sind noch nicht gegliedert."
                )
                if isinstance(count, int)
                else None,
            )
        elif name.startswith("transport."):
            self._transport_event(name, metadata)

    def _transport_event(self, name, metadata):
        reason = (
            metadata.get("reason") or metadata.get("failure_reason") or metadata.get("category")
        )
        reason = _clip(str(reason), MESSAGE_LIMIT) if reason else None
        if name in ("transport.websocket_opened", "transport.websocket_response_completed"):
            interval = metadata.get("ping_interval_seconds")
            if isinstance(interval, (int, float)):
                self.ping_interval = interval
            if name == "transport.websocket_opened" and metadata.get("bridged"):
                # MAE opens one connection per call; announce once an answer arrived.
                return
            with self.lock:
                if self.websocket_announced:
                    return
                self.websocket_announced = True
            interval = self.ping_interval
            self.add(
                "info",
                "Modellaufrufe laufen über WebSocket",
                f"Keepalive-Ping alle {interval:g} s"
                if isinstance(interval, (int, float))
                else "Mit Keepalive-Ping",
            )
        elif name == "transport.websocket_failed":
            self.add("warning", "WebSocket-Verbindung nicht möglich", reason)
        elif name == "transport.fallback_http":
            self.add("warning", "Modellverbindung läuft ab jetzt über HTTP", reason)
        elif name == "transport.websocket_closed" and metadata.get("abnormal"):
            self.add("warning", "WebSocket-Verbindung unerwartet getrennt", reason)

    def _job_error(self, error, label, target):
        from app.application.analysis.tasks.structured_tasks import (
            IncompleteTaskError,
            ProviderTaskError,
            TaskValidationError,
        )
        from app.infrastructure.budgeting import BudgetExceededError
        from app.infrastructure.work_pool import PauseRequested

        if error is None or isinstance(error, (asyncio.CancelledError, PauseRequested)):
            return
        message = _error_text(error) or ""
        if isinstance(error, (TaskValidationError, IncompleteTaskError)):
            with self.lock:
                self.counters["rejected"] += 1
            self.add(
                "warning",
                "Antwort abgelehnt",
                message + " Das Modell erhält eine Korrekturanfrage, sofern möglich.",
                label=label,
                target=target,
            )
        elif isinstance(error, BudgetExceededError):
            self.add(
                "info",
                "Arbeitspaket zu groß – wird aufgeteilt",
                message,
                label=label,
                target=target,
            )
        elif isinstance(error, ProviderTaskError):
            self.add(
                "error",
                "Modellaufruf endgültig fehlgeschlagen",
                message,
                label=label,
                target=target,
            )
        else:
            self.add("error", "Arbeitspaket fehlgeschlagen", message, label=label, target=target)

    def finish(self, status, error):
        if status in ("completed",):
            self.add("success", "Lauf abgeschlossen")
        elif status == "completed_with_warnings":
            self.add("success", "Lauf abgeschlossen, mit Hinweisen")
        elif status == "paused":
            self.add("info", "Lauf pausiert")
        elif status == "failed":
            self.add("error", "Lauf abgebrochen", error or None)
        with self.lock:
            self.calls.clear()
            self.finished = _now()
            # Release the stopped SDK client; only the protocol stays.
            self.client = None

    def snapshot(self, after=0):
        with self.lock:
            first = self.events[0]["seq"] if self.events else self.seq + 1
            return {
                "run_id": self.run_id,
                "seq": self.seq,
                "now": _now(),
                "started_at": self.started,
                "finished_at": self.finished,
                "last_activity_at": self.last_activity,
                "missed": max(0, first - after - 1) if after < first - 1 else 0,
                "events": [dict(e) for e in self.events if e["seq"] > after],
                "calls": [c.view() for c in self.calls.values()],
                "counters": dict(self.counters),
                "transport": self.transport_status(),
            }

    def transport_status(self):
        """WebSocket or HTTP, and when the far end last answered a keepalive ping."""
        if self.client is None or self.finished is not None:
            return None
        try:
            from app.adapters.outbound.copilot.model_transport import current_transport_status

            status = current_transport_status(self.client)
        except Exception:  # noqa: BLE001 — optional detail of the live view
            return None
        return status if isinstance(status, dict) else None


def active():
    return _current.get() is not None


def attach_client(client):
    """Let the live view report the transport of the run's Copilot client."""
    feed = _current.get()
    if feed is not None:
        feed.client = client


@contextmanager
def live_run(project):
    feed = LiveFeed(project)
    with _registry_lock:
        _feeds.pop(project.id, None)
        _feeds[project.id] = feed
        while len(_feeds) > MAX_FEEDS:
            _feeds.pop(next(iter(_feeds)))
    token = _current.set(feed)
    try:
        feed.add("stage", "Lauf gestartet")
        yield feed
    finally:
        _current.reset(token)
        with suppress(Exception):
            feed.finish(project.run.status, project.run.error)


@contextmanager
def live_call(kind, metadata=None, *, input_bytes=None):
    feed = _current.get()
    if feed is None:
        yield NO_CALL
        return
    try:
        call = feed.start_call(
            kind, {**diagnostics.context_metadata(), **(metadata or {})}, input_bytes
        )
    except Exception:  # noqa: BLE001
        yield NO_CALL
        return
    try:
        yield call
    except BaseException as error:
        if not call.done:
            call.failed(error)
        raise
    finally:
        feed.end_call(call)


def observe(name, metadata):
    feed = _current.get()
    if feed is None:
        return
    with suppress(Exception):  # the live view never disturbs the run
        feed.observe(name, metadata)


def snapshot(project_id, after=0):
    with _registry_lock:
        feed = _feeds.get(project_id)
    if feed is None:
        return {
            "run_id": None,
            "seq": 0,
            "now": _now(),
            "started_at": None,
            "finished_at": None,
            "last_activity_at": None,
            "missed": 0,
            "events": [],
            "calls": [],
            "counters": {},
        }
    return feed.snapshot(after)


diagnostics.set_live_view(active, observe)
