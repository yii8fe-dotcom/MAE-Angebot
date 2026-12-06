"""Content-free summaries of the MAE transport and the SDK's logical dispatches."""

import math
import os
import time
from collections import Counter
from datetime import timedelta
from enum import Enum

from app.infrastructure.diagnostics.diagnostic_errors import _inspect_field, _safe_id

MODEL_EVENTS = ("model.call_start", "model.call_failure", "model.call_finished")


def empty_transport(mode=None):
    return {
        "mode": mode,
        "model_advertises_websocket": None,
        "model_offer_basis": "unavailable",
        "keepalive_confirmed": False,
        "websocket": {
            "attempts": 0,
            "opened": 0,
            "failed": 0,
            "failure_reasons": {},
            "proxy_sources": {},
            "pings_sent": 0,
            "pongs_received": 0,
            "max_seconds_without_frames": 0.0,
            "closed_abnormally": 0,
            "responses_completed": 0,
            "connections_with_pong_and_completion": 0,
            "bridged_requests": 0,
        },
        "http": {
            "requests": 0,
            "failures": 0,
            "model_requests": 0,
            "blocked_model_requests": 0,
            "model_requests_after_fallback": 0,
            "completed_model_request_max_gap_seconds": None,
            "selection_reasons": {},
            "proxy_sources": {},
            "max_seconds_without_frames": 0.0,
        },
        "fallback_to_http": False,
        "fallback_reason": None,
        "verdict": "http_forced" if mode == "http" else "unknown",
    }


def transport_verdict(report):
    if report["mode"] == "http":
        return "http_forced"
    if report["http"]["model_requests_after_fallback"]:
        return "websocket_failed_fell_back_to_http"
    if report["http"]["selection_reasons"].get("fallback_attribution_unknown"):
        return "unknown"
    if report["websocket"]["responses_completed"]:
        return "websocket_used"
    if report["model_advertises_websocket"] is False and not report["websocket"]["attempts"]:
        return "websocket_not_offered_by_model"
    return "unknown"


def summarize_transports(reports):
    reports = list(reports)
    result = empty_transport()
    if not reports:
        return result
    for key, mixed in (
        ("mode", "mixed"),
        ("model_advertises_websocket", None),
        ("model_offer_basis", "mixed"),
    ):
        values = {report[key] for report in reports}
        result[key] = values.pop() if len(values) == 1 else mixed
    for section in ("websocket", "http"):
        for key, default in result[section].items():
            # Snapshots of earlier versions lack newer additive counters.
            values = [report[section].get(key, default) for report in reports]
            if isinstance(default, dict):
                counts = Counter()
                for value in values:
                    counts.update(value)
                result[section][key] = dict(counts)
            elif key == "max_seconds_without_frames":
                result[section][key] = max(values)
            elif key == "completed_model_request_max_gap_seconds":
                # Each client knows its latest completion. Client snapshots do not
                # establish completion order across clients.
                measured = [value for value in values if value is not None]
                result[section][key] = measured[0] if len(measured) == 1 else None
            else:
                result[section][key] = sum(values)
    reasons = {report["fallback_reason"] for report in reports if report["fallback_reason"]}
    result["fallback_to_http"] = bool(result["http"]["model_requests_after_fallback"])
    result["fallback_reason"] = next(iter(reasons), None) if len(reasons) <= 1 else "multiple"
    result["keepalive_confirmed"] = bool(
        result["websocket"]["connections_with_pong_and_completion"]
    )
    result["verdict"] = transport_verdict(result)
    return result


def trace_options(environ=None):
    env = os.environ if environ is None else environ

    def limit(name, default, minimum, maximum):
        try:
            value = int(env.get(name, default))
        except (TypeError, ValueError, OverflowError):
            value = default
        return max(minimum, min(maximum, value))

    return {
        "enabled": str(env.get("MAE_DIAGNOSTICS_SDK_TRACE", "0")).lower() in {"1", "true", "on"},
        "max_seconds": limit("MAE_DIAGNOSTICS_SDK_TRACE_SECONDS", 600, 1, 1800),
        "max_events": limit("MAE_DIAGNOSTICS_SDK_TRACE_EVENTS", 256, 1, 1024),
        "max_bytes": 256 * 1024,
        "scope": "run",
        "source": "public_session_events",
        "runtime_log_level": "none",
    }


def model_event_metadata(data):
    """Only public content-free fields. SDK duration values use timedelta."""
    result, inventory = {}, {}
    for key in (
        "turn_id",
        "interaction_id",
        "api_call_id",
        "provider_call_id",
        "service_request_id",
    ):
        value, unavailable = _inspect_field(data, key)
        safe = _safe_id(value)
        if safe is not None:
            result[key] = safe
        inventory[key] = (
            "source_unavailable"
            if unavailable
            else "not_provided"
            if value is None
            else "preserved"
            if safe is not None
            else "removed_for_privacy"
        )
    for key, allowed in (
        ("outcome", {"success", "error", "cancelled", "rejected"}),
        ("transport", {"http", "websocket"}),
        ("failure_kind", {"api", "transport"}),
    ):
        value, unavailable = _inspect_field(data, key)
        value = value.value if isinstance(value, Enum) else value
        if type(value) is str and value in allowed:
            result[key] = value
        inventory[key] = (
            "source_unavailable"
            if unavailable
            else "not_provided"
            if value is None
            else "preserved"
            if key in result
            else "removed_for_privacy"
        )
    for key in ("duration", "dispatch_duration"):
        value, unavailable = _inspect_field(data, key)
        seconds = value.total_seconds() if isinstance(value, timedelta) else None
        if seconds is not None and math.isfinite(seconds) and 0 <= seconds <= 86400:
            result[key + "_seconds"] = seconds
        inventory[key] = (
            "source_unavailable"
            if unavailable
            else "not_provided"
            if value is None
            else "preserved"
            if key + "_seconds" in result
            else "removed_for_privacy"
        )
    result["field_inventory"] = inventory
    result["observed_scope"] = "logical_model_dispatch_not_http_attempt"
    result["network_attempt_count"] = None
    result["observed_transport_timeout"] = None
    return result


class SDKTrace:
    """Constant-space counters and an admission budget shared by one run."""

    def __init__(self, *, started=None, options=None):
        self.options = trace_options() if options is None else options
        self.started = time.monotonic() if started is None else started
        self.seen = Counter()
        self.suppressed = Counter()
        self.events = 0
        self.bytes = 0
        self.stop_reason = None

    def observe(self, name, metadata, *, now=None):
        if name not in MODEL_EVENTS:
            return False
        self.seen[name] += 1
        # Failure evidence remains always on and does not consume optional detail
        # budget. Queue prioritization separately protects its terminal event.
        if name == "model.call_failure":
            return True
        reason = None
        if not self.options["enabled"]:
            reason = "disabled"
        elif (time.monotonic() if now is None else now) - self.started > self.options[
            "max_seconds"
        ]:
            reason = "duration_limit"
        elif self.events >= self.options["max_events"]:
            reason = "event_limit"
        # Metadata has a fixed field set and bounded IDs; charge a conservative
        # fixed reservation without serializing any raw SDK object.
        elif self.bytes + 2048 > self.options["max_bytes"]:
            reason = "byte_limit"
        if reason:
            self.suppressed[name] += 1
            self.stop_reason = reason
            return False
        self.events += 1
        self.bytes += 2048
        return True

    def snapshot(self):
        return {
            **self.options,
            "counter_scope": "run",
            "seen": dict(self.seen),
            "not_seen": [name for name in MODEL_EVENTS if not self.seen[name]],
            "admitted_detail_events": self.events,
            "reserved_detail_bytes": self.bytes,
            "suppressed_detail_events": dict(self.suppressed),
            "stop_reason": self.stop_reason,
            "network_attempts": "not_observable",
            "internal_backoff": "not_exposed",
            "actual_proxy_usage": "not_exposed",
        }
