"""Failures of a structured model task and how a provider failure is classified.

Task errors carry the reason a response was rejected; provider failures are mapped to a
small fixed vocabulary that decides whether a job is retried, recovered or reported."""

import asyncio
import math
import re

from app.infrastructure.budgeting import (
    BudgetExceededError,
)


class IncompleteTaskError(ValueError):
    recoverable_for_item = False
    response_failure_reason = None


class StaleTaskError(ValueError):
    pass


class TaskValidationError(ValueError):
    recoverable_for_item = False
    response_failure_reason = None


def can_split(error):
    """Only actual input overflow or observed output limits justify smaller packets."""
    return isinstance(error, BudgetExceededError) or getattr(
        error, "response_failure_reason", None
    ) in {"output_incomplete", "output_budget"}


def transient_error(error: Exception, *, ambient=None) -> bool:
    text = str(error).casefold()
    if any(
        value in text for value in ("quota", "weekly", "monthly", "credits", "proxy authentication")
    ) or re.search(r"\b40[13]\b", text):
        return False
    if sdk_retry_budget_exhausted(error):
        # The native runtime already retried this logical call. Do not multiply
        # its exhausted budget by the application's three-attempt loop.
        return False
    # Fatal causes first: a ConnectionError can carry a proxy login demand or a
    # refused token, which no retry fixes.
    reason = provider_failure_reason(error, ambient=ambient)
    if reason in {"auth", "proxy_auth", "quota"}:
        return False
    if isinstance(error, (TimeoutError, ConnectionError)):
        return True
    if reason in _ITEM_RECOVERABLE_REASONS:
        # Keep retry and item recovery consistent: a reason that may only become
        # recoverable after observed retries (e.g. 504, stream disconnect, timeout
        # text) must actually be retried instead of aborting the whole run.
        return True
    # Quota and authentication failures require a changed external state, not retries.
    return any(
        value in text
        for value in (
            "temporarily unavailable",
            "connection reset",
            "503",
            "502",
            "429",
            "rate limit",
        )
    )


class ProviderTaskError(ValueError):
    """Only sanitized external errors cross the engine/public ValueError boundary."""

    def __init__(
        self,
        message,
        *,
        recoverable_for_item=False,
        provider_failure_reason="unknown_provider_failure",
        retry_exhaustion="not_observed",
    ):
        super().__init__(message)
        self.provider_failure_reason = (
            provider_failure_reason
            if provider_failure_reason in _PROVIDER_FAILURE_REASONS
            else "unknown_provider_failure"
        )
        self.retry_exhaustion = (
            retry_exhaustion
            if retry_exhaustion in {"sdk_reported_exhausted", "application_attempt_limit"}
            else "not_observed"
        )
        self.recoverable_for_item = (
            recoverable_for_item is True
            and self.provider_failure_reason in _ITEM_RECOVERABLE_REASONS
            and self.retry_exhaustion != "not_observed"
        )


_ITEM_RECOVERABLE_REASONS = {
    "transport_interrupted",
    "request_timeout",
    "request_throttled",
    "request_unavailable",
}


_PROVIDER_FAILURE_REASONS = _ITEM_RECOVERABLE_REASONS | {
    "auth",
    "proxy_auth",
    "quota",
    "tls_validation",
    "runtime_exit",
    "unknown_provider_failure",
}


def sdk_retry_budget_exhausted(error):
    """Recognize the runtime's terminal wrapper, not arbitrary retry-looking words."""
    match = re.search(
        r"\bFailed to get response from (?:the )?(?:AI )?model\s*;\s*"
        r"retried ([0-9]{1,3}) times?\s*\(\s*total retry wait(?: time)?\s*[:=]?\s*"
        r"([0-9]{1,5}(?:\.[0-9]{1,6})?) seconds?\s*\)",
        str(error)[:8192],
        re.IGNORECASE,
    )
    return bool(match and float(match.group(2)) <= 86400)


def _provider_scope_has_only_cancellation_causes(error, ambient=None):
    """Flat SDK failures and Python's timeout-from-cancellation are understood.

    `ambient` is the exception the caller was already handling when it started the
    provider call (e.g. a split after an input-budget overflow). Python attaches it
    implicitly as `__context__`, but it is not a cause of this provider failure.
    """
    pending, seen = [(error, ())], set()
    while pending:
        current, ancestors = pending.pop()
        identity = id(current)
        if identity in ancestors:
            return False
        if identity in seen:
            continue
        if len(seen) >= 16 or isinstance(current, BaseExceptionGroup):
            return False
        if current is not error and not isinstance(current, asyncio.CancelledError):
            return False
        seen.add(identity)
        try:
            cause = getattr(current, "__cause__", None)
            context = getattr(current, "__context__", None)
        except Exception:  # noqa: BLE001 — external exception fields may be unavailable
            return False
        if ambient is not None and context is ambient:
            context = None
        for relation in (cause, context):
            if relation is not None:
                if not isinstance(relation, BaseException):
                    return False
                pending.append((relation, (*ancestors, identity)))
    return True


def provider_failure_reason(error, *, ambient=None):
    """Conservative request scope; never infer recovery from 'sending request' alone."""
    if not _provider_scope_has_only_cancellation_causes(error, ambient):
        # Do not let a transient outer message hide an unclassified fatal cause.
        return "unknown_provider_failure"
    raw = str(error)
    if len(raw) > 8192:
        # A clipped message could hide a permanent cause after a transport prefix.
        return "unknown_provider_failure"
    text = raw.casefold()
    try:
        status = getattr(error, "status_code", None)
    except Exception:  # noqa: BLE001 — external exception properties are not trusted
        return "unknown_provider_failure"
    statuses = {status} if type(status) is int else set()
    statuses.update(
        int(match.group(1))
        for match in re.finditer(
            r"(?:\bhttp(?:/[12](?:\.\d)?)?\s+|\bstatus(?:[_ ]code)?\s*[:=]?\s*|\A)([45][0-9]{2})(?![0-9])",
            text,
        )
    )
    if any(value in text for value in ("quota", "weekly", "monthly", "credits")):
        return "quota"
    # A proxy demanding its own login is a network cause, not a refused GitHub token.
    if 407 in statuses or "proxy authentication" in text:
        return "proxy_auth"
    # A 5xx naming e.g. an "authentication service" is an outage, not a refusal.
    server_error = any(500 <= status <= 599 for status in statuses)
    if (
        statuses & {401, 403}
        or not server_error
        and any(
            value in text
            for value in (
                "unauthorized",
                "unauthorised",
                "authenticat",
                "authorization",
                "invalid_api_key",
                "invalid token",
                "bad credentials",
                "token expired",
                "forbidden",
                "permission denied",
            )
        )
    ):
        return "auth"
    if any(
        value in text
        for value in (
            "certificate verify",
            "certificate_verify_failed",
            "invalid peer certificate",
            "unknownissuer",
            "unknown issuer",
            "unable to get local issuer certificate",
            "self signed certificate",
            "self-signed certificate",
            "certificate has expired",
            "certificate expired",
            "certificate not valid",
            "hostname mismatch",
        )
    ):
        return "tls_validation"
    if type(error).__name__ == "ProcessExitedError" or any(
        value in text
        for value in (
            "runtime process exited",
            "runtime process terminated",
            "cli process exited",
            "copilot process exited",
            "stdio pipe closed",
        )
    ):
        return "runtime_exit"
    if isinstance(error, TimeoutError):
        return "request_timeout"
    if 429 in statuses:
        return "request_throttled"
    if statuses & {502, 503, 504}:
        return "request_unavailable"
    if isinstance(error, ConnectionError) or any(
        value in text
        for value in (
            "connection reset",
            "peer closed connection",
            "socket hang up",
            "unexpected eof",
            "stream disconnected",
            "error reading a body from connection",
        )
    ):
        return "transport_interrupted"
    if any(
        value in text
        for value in (
            "socket timed out",
            "connection timed out",
            "request timed out",
            "read timeout",
            "deadline has elapsed",
            "deadline exceeded",
        )
    ):
        return "request_timeout"
    return "unknown_provider_failure"


def retry_delay(error, attempt):
    raw = getattr(error, "retry_after_seconds", None) or getattr(error, "retry_after", None)
    headers = getattr(error, "headers", {}) or {}
    raw = raw or headers.get("Retry-After") or headers.get("retry-after")
    try:
        seconds = float(raw)
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    except (ValueError, TypeError):
        pass
    return (5 if "429" in str(error) or "rate limit" in str(error).casefold() else 0.5) * 2**attempt
