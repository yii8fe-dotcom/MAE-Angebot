"""Bounded JSON tasks in isolated Copilot sessions, with durable validated jobs."""

import asyncio
import json
import math
import re
import sys
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field, fields
from functools import cache
from uuid import uuid4

from pydantic import ValidationError

from app.adapters.outbound.copilot.copilot_adapter import session_transport_options
from app.adapters.outbound.copilot.copilot_models import session_options, task_timeout
from app.application.analysis.processing_issues import (
    deferred_response,
    issue_key,
    note_issue,
    resolve_issue,
)
from app.application.analysis.prompts.prompt_registry import SYSTEM_POLICY_VERSION, prompt_version
from app.application.analysis.retrieval import fingerprint, token_upper_bound
from app.application.analysis.tasks.live_activity import live_call
from app.domain.evidence_models import CitationRepairPlan, EvidenceJob
from app.domain.models import Run
from app.infrastructure.budgeting import (
    DEFAULT_BUDGET_STRATEGY,
    OUTPUT_BUDGET_POLICY,
    PROVIDER_OUTPUT_POLICY,
    BudgetExceededError,
    BudgetStrategy,
    capped_input_tokens,
    estimate_tokens,
    estimate_tokens_for_bytes,
    output_exceeds_budget,
)
from app.infrastructure.diagnostics.diagnostic_errors import attach_validation_details
from app.infrastructure.diagnostics.diagnostics import (
    cancellation_metadata,
    diagnostic_context,
    job_scope,
    link_failure,
    operation,
    preserve_failure,
    record,
    record_failure,
)
from app.infrastructure.response_validation import json_content, response_shape, validation_feedback
from app.infrastructure.work_pool import PauseRequested, bounded_map

TASK_VERSION = "mea-structured-v2"
VALIDATION_RETRY = """\nThe previous response failed schema, ID or source validation. Address
each reported field and validation reason in _validation_retry.errors. Regenerate the complete
response using only the unchanged original data. Copy allowed requirement, condition and source
IDs exactly. Quotes must be verbatim substrings of the correct original source, including table
and Markdown characters. Do not fabricate quote repairs, missing facts or omitted checks.
Do not skip sources. Reference information alone cannot prove supplier fulfillment."""
from app.application.analysis.prompts.prompt_registry import SYSTEM


def _input_shape(value):
    if isinstance(value, dict):
        return {key: _input_shape(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        return sorted({fingerprint(_input_shape(item)) for item in value})
    return type(value).__name__


@dataclass(frozen=True)
class TaskBudget:
    context_tokens: int
    input_tokens: int
    output_tokens: int
    overhead: int = 1024
    strategy: BudgetStrategy = DEFAULT_BUDGET_STRATEGY
    reserve: int = 8192
    output_policy: str = OUTPUT_BUDGET_POLICY
    # Carries the live usage feedback of the run; never part of a signature or comparison.
    run: Run | None = field(default=None, compare=False, repr=False)
    # The ~200 KB packet cap applies to tasks that split their sources into windows.
    # Tasks that must see a whole catalogue or offer use the model's full input limit;
    # their different input_tokens already distinguish their signatures.
    packet_cap: bool = field(default=True, compare=False)

    def __post_init__(self):
        if self.packet_cap:
            object.__setattr__(
                self, "input_tokens", capped_input_tokens(self.input_tokens, self.strategy)
            )

    @property
    def settings(self):
        return {f.name: getattr(self, f.name) for f in fields(self) if f.compare}

    @classmethod
    def from_run(cls, run, *, mapping=False, full=False):
        names = (
            ("mapping_context_tokens", "mapping_input_tokens", "mapping_output_tokens")
            if mapping
            else ("context_tokens", "job_input_tokens", "output_tokens")
        )
        values = [getattr(run, name, None) for name in names]
        if any(not isinstance(value, int) or value <= 0 for value in values):
            raise ValueError("Für die Analyse fehlen bestätigte positive Modell- und Jobbudgets.")
        output_policy = (
            PROVIDER_OUTPUT_POLICY
            if run.requested_output_tokens is None
            and (mapping or run.provider_output_tokens == values[2])
            else OUTPUT_BUDGET_POLICY
        )
        if full and not mapping:
            values[1] = full_input_tokens(run, values[1])
        return cls(
            *values,
            strategy=run.budget_strategy,
            reserve=run.context_reserve_tokens,
            run=run,
            output_policy=output_policy,
            packet_cap=not (full and not mapping),
        )

    def input_estimate(self, prompt):
        return self.input_estimate_for_bytes(token_upper_bound(SYSTEM + prompt))

    def input_estimate_for_bytes(self, size):
        return estimate_tokens_for_bytes(size, self.strategy) + self.overhead

    def observe_input(self, estimate, reported):
        if self.run is not None and reported > estimate:
            self.run.input_token_factor = max(self.run.input_token_factor, reported / estimate)

    def adjusted_input(self, estimate):
        return math.ceil(estimate * (self.run.input_token_factor if self.run else 1))

    def check_estimate(self, estimate):
        bound = self.adjusted_input(estimate)
        if bound > self.input_tokens:
            raise BudgetExceededError(
                "Das Arbeitspaket überschreitet das Eingabebudget; keine Kürzung."
            )
        return bound

    def check_input(self, prompt):
        return self.check_estimate(self.input_estimate(prompt))

    def count(self, text):
        return estimate_tokens(text, self.strategy)

    def response_limit(self, prompt):
        return min(
            self.output_tokens, self.context_tokens - self.check_input(prompt) - self.reserve
        )

    @property
    def output_byte_limit(self):
        if self.output_policy == PROVIDER_OUTPUT_POLICY:
            return None
        return self.output_tokens * (1 if self.strategy == "utf8-bound" else 4)


class IncompleteTaskError(ValueError):
    recoverable_for_item = False
    response_failure_reason = None


class StaleTaskError(ValueError):
    pass


class TaskValidationError(ValueError):
    recoverable_for_item = False
    response_failure_reason = None


_RESPONSE_CAPTURE_STAGES = {
    "json_invalid": "json",
    "schema_invalid": "schema",
    "source_validation": "semantic",
    "output_incomplete": "completeness",
    "model_incomplete": "completeness",
    "condition_incomplete": "completeness",
    "output_budget": "output_budget",
}


def _response_failure(error, reason):
    """Only rejected model output may be deferred after the caller's fallbacks."""
    if reason in _RESPONSE_CAPTURE_STAGES or reason == "cached_incomplete":
        error.recoverable_for_item = True
        error.response_failure_reason = reason
    return error


def can_split(error):
    """Only actual input overflow or observed output limits justify smaller packets."""
    return isinstance(error, BudgetExceededError) or getattr(
        error, "response_failure_reason", None
    ) in {"output_incomplete", "output_budget"}


@cache
def prompt_schema(response_model):
    def compact(node):
        if isinstance(node, list):
            return [compact(item) for item in node]
        if isinstance(node, dict):
            return {
                key: compact(value)
                for key, value in node.items()
                if key != "title" or not isinstance(value, str)
            }
        return node

    return compact(response_model.model_json_schema())


def job_key(kind, model, options, prompt, strategy, output_policy, reuse_scope=None):
    return fingerprint(
        [
            TASK_VERSION,
            model,
            options,
            SYSTEM,
            prompt_version(kind),
            SYSTEM_POLICY_VERSION,
            strategy,
            output_policy,
            prompt,
            *([reuse_scope] if reuse_scope is not None else []),
        ]
    )


def make_prompt(task: str, instruction: str, payload: dict, response_model, budget: TaskBudget):
    body = {
        "task": task,
        "instruction": instruction,
        "output_schema": prompt_schema(response_model),
        "source_data": payload,
        "max_output_tokens": budget.output_tokens,
    }
    if budget.output_byte_limit is not None:
        body["max_output_utf8_bytes"] = budget.output_byte_limit
    while True:
        prompt = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        available = budget.response_limit(prompt)
        if available <= 0:
            raise BudgetExceededError("Der vollständige Prompt lässt keinen Antwortkontext frei.")
        if body["max_output_tokens"] <= available:
            return prompt
        body["max_output_tokens"] = available
        if "max_output_utf8_bytes" in body:
            body["max_output_utf8_bytes"] = available * (
                1 if budget.strategy == "utf8-bound" else 4
            )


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


async def isolated_json_call(
    client,
    model,
    task,
    payload,
    prompt,
    schema,
    *,
    reasoning_effort=None,
    context_tier="default",
    usage=None,
    observe_input=None,
):
    # The packet cap is enforced by TaskBudget before a job is sent. Diagnostic
    # replays and connection probes may deliberately send other sizes.
    input_bytes = token_upper_bound(SYSTEM + prompt)
    if callable(getattr(client, "run_structured_task", None)):
        return await client.run_structured_task(task, payload, schema, model)
    from copilot.generated.rpc import PermissionDecisionReject

    session = None
    pending_error = None
    usage_events = 0
    if usage is not None:
        # Usage totals may include earlier attempts; response size belongs to this call.
        usage["response_tokens"] = None
        usage["provider_output_incomplete"] = False

    def on_event(event):
        nonlocal usage_events
        call.on_sdk_event(event)
        live.on_sdk_event(event)
        if (
            usage is None
            or getattr(getattr(event, "type", None), "value", getattr(event, "type", None))
            != "assistant.usage"
        ):
            return
        data = getattr(event, "data", None)
        usage_events += 1
        if getattr(data, "finish_reason", None) in {
            "length",
            "max_tokens",
            "max_output_tokens",
            "content_filter",
        }:
            usage["provider_output_incomplete"] = True
        for name in ("input_tokens", "output_tokens", "cache_read_tokens", "reasoning_tokens"):
            value = getattr(data, name, None)
            if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
                usage[name] = usage.get(name, 0) + int(value)
                if name == "input_tokens" and observe_input:
                    observe_input(value)
        output = getattr(data, "output_tokens", None)
        reasoning = getattr(data, "reasoning_tokens", None)
        usage["response_tokens"] = (
            output - reasoning
            if usage_events == 1
            and type(output) is int
            and type(reasoning) is int
            and 0 <= reasoning < output
            else None
        )

    with (
        operation(
            "structured.call",
            kind=task,
            model=model,
            reasoning_effort=reasoning_effort,
            context_tier=context_tier,
            timeout_seconds=task_timeout(reasoning_effort, task=task),
            input_bytes=input_bytes,
        ) as call,
        live_call(task, input_bytes=input_bytes) as live,
    ):
        try:
            with operation("session.create"):
                session = await client.create_session(
                    model=model,
                    **session_transport_options(client, model),
                    reasoning_effort=reasoning_effort,
                    context_tier=context_tier,
                    available_tools=[],
                    tools=[],
                    mcp_servers={},
                    system_message={"mode": "replace", "content": SYSTEM},
                    on_permission_request=lambda *_: PermissionDecisionReject(
                        feedback="MAE permits no tool execution."
                    ),
                    infinite_sessions={"enabled": False},
                    enable_session_store=False,
                    enable_session_telemetry=False,
                    enable_config_discovery=False,
                    skip_custom_instructions=True,
                    enable_skills=False,
                    enable_file_hooks=False,
                    enable_host_git_operations=False,
                    # Deltas only feed the live view; the answer is the final message.
                    streaming=True,
                    on_event=on_event,
                )
            with operation(
                "send_and_wait", timeout_seconds=task_timeout(reasoning_effort, task=task)
            ):
                answer = await session.send_and_wait(
                    prompt, timeout=task_timeout(reasoning_effort, task=task)
                )
            content = getattr(getattr(answer, "data", None), "content", None)
            # A completed request with no text is an invalid response, handled by
            # the same bounded correction as other format errors, not a service outage.
            content = content if isinstance(content, str) else ""
            live.answer(content)
            return content
        except BaseException as error:
            pending_error = error
            if not isinstance(error, asyncio.CancelledError):
                # Capture the provider failure before an abort/disconnect await can be cancelled.
                record_failure(error, failure_origin="provider")
            if session:
                with (
                    suppress(Exception),
                    operation("session.abort", timeout_seconds=5),
                    preserve_failure(error),
                ):
                    await asyncio.wait_for(session.abort(), 5)
            raise
        finally:
            if session:
                with (
                    suppress(Exception),
                    operation("session.disconnect", timeout_seconds=5),
                    preserve_failure(pending_error),
                ):
                    await asyncio.wait_for(session.disconnect(), 5)


def full_input_tokens(run, job_input):
    """The model's own input limit, as resolve_budgets computes it before the packet cap.

    A job budget below the cap (an explicit request or a small model) stays as it is.
    """
    if job_input < capped_input_tokens(job_input + 1, run.budget_strategy):
        return job_input
    context = run.context_tokens
    maximum = min(context - run.context_reserve_tokens - 1, run.provider_input_tokens or context)
    if run.requested_input_tokens is not None:
        maximum = min(maximum, run.requested_input_tokens)
    return max(job_input, maximum)


# Tasks that need the whole catalogue or the whole offer in one call or session.
FULL_CONTEXT_KINDS = frozenset(
    {
        "requirement_deduplication",
        "comparison_batch",
        "comparison_batch_correction",
        "criterion_evidence",
        "criterion_part_evidence",
        "comparison_part",
        "comparison_part_correction",
        "comparison_part_resolution",
        "comparison_resolution",
        "offer_part_plan",
        "offer_element_subdivision",
        # One criterion across all suppliers, with every cited original section.
        # Diagnose 5 (v0.1.10): three criteria exceeded 200 KB and stayed unscored.
        "criterion_scoring",
    }
)


class StructuredTaskRunner:
    def __init__(self, project, client, store, *, role="evaluation"):
        self.project, self.client, self.store = project, client, store
        mapping = role == "mapping" and bool(project.run.mapping_model)
        self.budget = TaskBudget.from_run(project.run, mapping=mapping)
        self.full_budget = TaskBudget.from_run(project.run, mapping=mapping, full=True)
        self.run_id = getattr(project.run, "id", None)
        self.project_revision = getattr(project, "revision", None)
        self.role = role
        self.evaluation_model = project.run.model
        self.model = (
            (project.run.mapping_model or project.run.model)
            if role == "mapping"
            else project.run.model
        )
        self.options = session_options(project.run)
        if role == "mapping" and project.run.mapping_model:
            self.options = {
                "reasoning_effort": project.run.mapping_reasoning_effort,
                "context_tier": project.run.mapping_context_tier,
            }
        self.settings = self._settings()
        self.used_jobs = []
        self.deferred_issues = set()
        self.provider_successes = 0
        self._job_locks = {}
        self._provider_slots = asyncio.Semaphore(project.run.text_concurrency)
        self._cooldown_until = 0.0
        self._rejected_answers = {}

    def budget_for(self, kind):
        return self.full_budget if kind in FULL_CONTEXT_KINDS else self.budget

    def signature(self, kind, instruction, response_model):
        return [
            TASK_VERSION,
            self.model,
            self.options,
            self.budget_for(kind).settings,
            SYSTEM_POLICY_VERSION,
            SYSTEM,
            prompt_version(kind),
            instruction,
            response_model.model_json_schema(),
        ]

    def check_pause(self):
        self.assert_current()
        if self.project.run.pause_requested:
            raise PauseRequested()

    async def map(self, items, operation):
        async def complete_item(item):
            try:
                return await operation(item)
            except (TaskValidationError, IncompleteTaskError) as error:
                # Only the rejection which escapes all source/batch fallbacks may
                # retry on an explicit later resume. Split parents keep their
                # cached decision so validated children are reused without calls.
                if error.recoverable_for_item:
                    job = self.project.analysis.jobs.get(getattr(error, "_response_job_id", None))
                    if job is not None and job.status == "failed":
                        self.publish_job(job.model_copy(update={"response_retry_on_resume": True}))
                raise

        return await bounded_map(
            items,
            complete_item,
            limit=self.project.run.text_concurrency,
            paused=lambda: self.project.run.pause_requested,
            recoverable=lambda error: (
                isinstance(error, (ProviderTaskError, TaskValidationError, IncompleteTaskError))
                and error.recoverable_for_item
            ),
            provider_progress=lambda: self.provider_successes,
        )

    async def collect(
        self,
        items,
        operation,
        *,
        phase,
        key,
        target=lambda item: {},
        limit=None,
        members=lambda item: (item,),
    ):
        """Consume valid independent units; record rejected units without inventing results."""
        items = list(items)

        def recoverable(error):
            return isinstance(error, BudgetExceededError) or (
                isinstance(error, (TaskValidationError, IncompleteTaskError, ProviderTaskError))
                and error.recoverable_for_item
            )

        async def execute(item):
            try:
                value = await operation(item)
            except Exception as error:
                self.allow_retry_on_resume(error)
                if recoverable(error):
                    # A later quota/auth/storage failure may prevent the pool from
                    # returning. Publish this completed failure before continuing.
                    self.assert_current()
                    for member in members(item):
                        note_issue(
                            self.project,
                            phase,
                            str(key(member)),
                            error=error,
                            reason=getattr(error, "issue_reason", None)
                            or "Das vollständige Arbeitspaket passt nicht ins Eingabebudget."
                            if isinstance(error, BudgetExceededError)
                            else None,
                            **target(member),
                        )
                    self.save()
                raise
            self.assert_current()
            for member in members(item):
                unit = str(key(member))
                prior = self.project.analysis.processing_issues.get(issue_key(phase, unit))
                if prior and prior.status != "resolved":
                    resolve_issue(self.project, phase, unit)
                    self.save()
            return value

        outcome = await bounded_map(
            items,
            execute,
            limit=self.project.run.text_concurrency if limit is None else limit,
            paused=lambda: self.project.run.pause_requested,
            recoverable=recoverable,
            provider_progress=lambda: self.provider_successes,
            allow_partial=True,
        )
        self.assert_current()
        valid = []
        for index, item in enumerate(items):
            if index not in outcome.failures:
                valid.append((item, outcome.values[index]))
        self.save()
        return valid

    def allow_retry_on_resume(self, error):
        """A finally rejected answer may be requested again after an explicit resume."""
        if isinstance(error, (TaskValidationError, IncompleteTaskError)):
            job = self.project.analysis.jobs.get(getattr(error, "_response_job_id", None))
            if job and error.recoverable_for_item:
                self.publish_job(job.model_copy(update={"response_retry_on_resume": True}))

    def publish_job(self, job):
        # The sole job writer. Workers never receive the Project or store. No await
        # between authoritative-state validation and FULL SQLite publication.
        with getattr(self.store, "lock", nullcontext()):
            self.assert_current()
            prior = self.project.analysis.jobs.get(job.id)
            self.project.analysis.jobs[job.id] = job
            try:
                self.store.save(self.project)
            except BaseException:
                if prior is None:
                    self.project.analysis.jobs.pop(job.id, None)
                else:
                    self.project.analysis.jobs[job.id] = prior
                raise

    def save(self):
        with getattr(self.store, "lock", nullcontext()):
            self.assert_current()
            self.store.save(self.project)

    async def wait_provider(self):
        if self._cooldown_until > time.monotonic():
            with operation("provider.cooldown", queue_kind="cooldown"):
                while self._cooldown_until > time.monotonic():
                    self.check_pause()
                    await asyncio.sleep(min(0.25, self._cooldown_until - time.monotonic()))
                self.check_pause()
        else:
            self.check_pause()

    def _settings(self):
        return self.project.run.model_dump(
            include={
                "model",
                "mapping_model",
                "reasoning_effort",
                "context_tier",
                "mapping_reasoning_effort",
                "mapping_context_tier",
                "job_input_tokens",
                "output_tokens",
                "analysis_mode",
                "comparison_policy",
                "comparison_batch_size",
                "comparison_session_limit",
                "budget_strategy",
                "reader_model",
                "reader_reasoning_effort",
                "reader_context_tier",
                "context_tokens",
                "mapping_context_tokens",
                "mapping_input_tokens",
                "mapping_output_tokens",
                "requested_input_tokens",
                "requested_output_tokens",
                "provider_output_tokens",
                "context_reserve_tokens",
            }
        )

    def assert_current(self):
        authoritative = self.project
        if callable(getattr(self.store, "get", None)):
            try:
                authoritative = self.store.get(self.project.id)
            except KeyError:
                # Newly constructed projects have no durable checkpoint yet.
                pass
        if (
            authoritative is not self.project
            or getattr(authoritative.run, "id", None) != self.run_id
            or getattr(authoritative, "revision", None) != self.project_revision
            or self._settings() != self.settings
            or getattr(self.project.run, "id", None) != self.run_id
            or getattr(self.project, "revision", None) != self.project_revision
        ):
            raise StaleTaskError(
                "Ein überholter Auftrag darf den geänderten Projektstand nicht überschreiben."
            )

    async def correct_rows(self, kind, instruction, payload, field, pending, model, valid):
        """Reuse accepted correction rows on resume and issue at most one fresh correction."""
        cached = {
            j.id
            for j in self.project.analysis.jobs.values()
            if j.kind == kind and j.status == "completed"
        }
        accepted = []
        while pending:

            def check(response, requested=pending):
                response.retain(requested, valid)
                if not response.rows:
                    raise ValueError("Keine der angeforderten Zeilen wurde gültig beantwortet.")

            try:
                response, job = await self.run(
                    kind,
                    instruction,
                    {**payload, field: list(pending.values())},
                    model,
                    check,
                    correct=False,
                    # Row corrections keep every valid row; rows still missing stay
                    # pending, so the model's own complete flag decides nothing here.
                    partial=True,
                )
            except ValueError as error:
                if not (
                    isinstance(error, BudgetExceededError)
                    or getattr(error, "recoverable_for_item", False)
                ):
                    raise
                self.allow_retry_on_resume(error)
                return accepted, error
            accepted.extend((row, job) for row in response.rows)
            answered = {r.id for r in response.rows}
            pending = {k: v for k, v in pending.items() if k not in answered}
            if pending and job not in cached:
                error = _response_failure(
                    TaskValidationError("Zeilen blieben ungültig."), "source_validation"
                )
                error._response_job_id = job
                return accepted, error
        return accepted, None

    async def run(
        self,
        kind,
        instruction,
        payload,
        response_model,
        validator=None,
        *,
        correct=True,
        split_incomplete=False,
        reuse_scope=None,
        partial=False,
    ):
        budget = self.budget_for(kind)
        # Serialize before yielding: the provider cannot mutate shared planning inputs.
        payload = json.loads(json.dumps(payload, ensure_ascii=False))
        prompt = make_prompt(kind, instruction, payload, response_model, budget)
        key = job_key(
            kind,
            self.model,
            self.options,
            prompt,
            budget.strategy,
            budget.output_policy,
            reuse_scope,
        )
        lock = self._job_locks.setdefault(key, asyncio.Lock())
        retry_parent = payload.get("_validation_retry")
        with job_scope(
            kind + ":" + key,
            str(uuid4()),
            kind=kind,
            model=self.model,
            parent_job_id=retry_parent.get("parent_job")
            if isinstance(retry_parent, dict)
            else None,
        ):
            queued = time.monotonic()
            record("job.enqueued", queue_kind="job_lock")
            async with lock:
                record(
                    "job.acquired", queue_kind="job_lock", wait_seconds=time.monotonic() - queued
                )
                prior = self.project.analysis.jobs.get(kind + ":" + key)
                correction = "_validation_retry" in payload or not correct
                if not (
                    not correction
                    and prior
                    and prior.status == "failed"
                    and prior.provider_error_category == "validation"
                ):
                    try:
                        return await self._run_locked(
                            kind,
                            prompt,
                            key,
                            payload,
                            response_model,
                            validator,
                            split_incomplete=split_incomplete,
                            partial=partial,
                        )
                    except TaskValidationError as error:
                        if correction or not error.recoverable_for_item:
                            raise
                else:
                    record(
                        "job.lifecycle",
                        disposition="cached_validation_rejection",
                        prior_attempts=prior.attempts,
                        status="not_executed",
                    )
                    record("job.skipped", status="not_executed")
                # A separate fingerprint preserves the rejected parent and the complete
                # correction prompt. This also coalesces duplicates and reuses a valid
                # correction on resume without reissuing the invalid parent task.
                parent = self.project.analysis.jobs[kind + ":" + key]
                previous_correction = self.project.analysis.jobs.get(parent.correction_job_id)
                retry_payload = (
                    json.loads(previous_correction.prompt)["source_data"]
                    if previous_correction
                    else {
                        **payload,
                        "_validation_retry": {
                            **(
                                {}
                                if reuse_scope is not None
                                else {
                                    "policy": "field-feedback-v3",
                                    "parent_job": parent.id,
                                }
                            ),
                            "errors": parent.validation_feedback,
                            **(
                                {"rejected_answer": self._rejected_answers[parent.id]}
                                if parent.id in self._rejected_answers
                                else {}
                            ),
                        },
                    }
                )
                try:
                    retry_prompt = make_prompt(
                        kind,
                        instruction + VALIDATION_RETRY,
                        retry_payload,
                        response_model,
                        budget,
                    )
                except BudgetExceededError as overflow:
                    overflow._response_job_id = parent.id
                    # The invalid answer is optional repair context, not an original
                    # source. Keep ALL originals and exact field feedback. Never trim
                    # original evidence merely to echo a potentially huge bad answer.
                    if "rejected_answer" not in retry_payload["_validation_retry"]:
                        raise
                    retry_payload["_validation_retry"].pop("rejected_answer")
                    retry_payload["_validation_retry"]["rejected_answer_omitted"] = (
                        "Die vorige Fehlantwort passt zusätzlich zu Originalquellen, "
                        "Schema und Prüfdetails nicht ins bestätigte Eingabebudget. "
                        "Erstelle die vollständige korrigierte Antwort aus den Originalquellen."
                    )
                    try:
                        retry_prompt = make_prompt(
                            kind,
                            instruction + VALIDATION_RETRY,
                            retry_payload,
                            response_model,
                            budget,
                        )
                    except BudgetExceededError as overflow:
                        overflow._response_job_id = parent.id
                        raise
                correction_id = (
                    kind
                    + ":"
                    + job_key(
                        kind,
                        self.model,
                        self.options,
                        retry_prompt,
                        budget.strategy,
                        budget.output_policy,
                        reuse_scope,
                    )
                )
                self.publish_job(parent.model_copy(update={"correction_job_id": correction_id}))
                return await self.run(
                    kind,
                    instruction + VALIDATION_RETRY,
                    retry_payload,
                    response_model,
                    validator,
                    split_incomplete=split_incomplete,
                    reuse_scope=reuse_scope,
                )

    async def _run_locked(
        self,
        kind,
        prompt,
        identity,
        payload,
        response_model,
        validator=None,
        *,
        split_incomplete=False,
        partial=False,
    ):
        project = self.project
        budget = self.budget_for(kind)
        self.assert_current()
        prompt_limits = json.loads(prompt)
        job_id = kind + ":" + identity
        prior = project.analysis.jobs.get(job_id)
        if prior and prior.status == "completed":
            try:
                result = response_model.model_validate(prior.result)
                if not result.complete and not partial:
                    raise IncompleteTaskError(
                        "Ein unvollständiger gespeicherter Auftrag darf nicht wiederverwendet werden."
                    )
                if validator and isinstance(validator(result), CitationRepairPlan):
                    raise ValueError("Gespeicherte Einträge enthalten ungültige Quellenbelege.")
            except BaseException as error:
                rejected = error
                if isinstance(error, ValueError) and not isinstance(
                    error, (StaleTaskError, ProviderTaskError)
                ):
                    attach_validation_details(error, response_model)
                    rejected = link_failure(
                        TaskValidationError(
                            "Ein gespeichertes Ergebnis besteht die erneute Prüfung nicht."
                        ),
                        error,
                    )
                record("job.lifecycle", disposition="cache_invalid", prior_attempts=prior.attempts)
                record(
                    "job.error",
                    error=rejected,
                    **(
                        cancellation_metadata() if isinstance(error, asyncio.CancelledError) else {}
                    ),
                )
                if rejected is not error:
                    raise rejected from None
                raise
            self.used_jobs.append(job_id)
            project.analysis.metrics["job_cache_hits"] = (
                project.analysis.metrics.get("job_cache_hits", 0) + 1
            )
            record("job.lifecycle", disposition="cache_reused", prior_attempts=prior.attempts)
            return result, job_id
        if (
            prior
            and prior.status == "failed"
            and prior.provider_error_category == "incomplete"
            and (not prior.response_retry_on_resume or deferred_response(prior))
        ):
            record(
                "job.lifecycle",
                disposition="cached_incomplete",
                prior_attempts=prior.attempts,
                status="not_executed",
            )
            record("job.skipped", status="not_executed")
            rejected = _response_failure(
                IncompleteTaskError(
                    "Dieses unveränderte Paket benötigt die gespeicherte sichere Unterteilung."
                ),
                prior.response_failure_reason or "cached_incomplete",
            )
            rejected._response_job_id = prior.id
            raise rejected
        self.check_pause()
        record(
            "job.lifecycle",
            disposition="resumed" if prior else "new",
            prior_attempts=prior.attempts if prior else 0,
        )
        estimate = budget.input_estimate(prompt)
        job = EvidenceJob(
            id=job_id,
            kind=kind,
            output_budget_policy=budget.output_policy,
            attempts=prior.attempts if prior else 0,
            fingerprint=identity,
            effective_input_limit=budget.input_tokens,
            effective_output_limit=prompt_limits["max_output_tokens"],
            prompt=prompt,
            model=self.model or "",
            **self.options,
            requirement_id=payload.get("requirement", {}).get("id"),
            supplier_id=payload.get("supplier_id"),
            task_version=prompt_version(kind),
            system_policy_version=SYSTEM_POLICY_VERSION,
            input_schema_hash=fingerprint(_input_shape(payload)),
            output_schema_hash=fingerprint(prompt_schema(response_model)),
            source_fingerprint=fingerprint(payload),
            prompt_sha256=fingerprint([SYSTEM, prompt]),
            budget_strategy=budget.strategy,
            input_utf8_bytes=token_upper_bound(SYSTEM + prompt),
        )
        started = time.perf_counter()
        usage = {}
        # Splits and fallbacks call this from inside their own `except` blocks.
        ambient = sys.exception()
        try:
            for attempt in range(3):
                self.check_pause()
                await self.wait_provider()
                queued = time.monotonic()
                record("job.enqueued", queue_kind="provider_slot", retry_attempt=attempt + 1)
                async with self._provider_slots:
                    record(
                        "job.acquired",
                        queue_kind="provider_slot",
                        retry_attempt=attempt + 1,
                        wait_seconds=time.monotonic() - queued,
                    )
                    await self.wait_provider()
                    # A sibling call may have updated the run estimate while this job was queued.
                    job.input_tokens_bound = budget.check_estimate(estimate)
                    if (
                        job.input_tokens_bound + job.effective_output_limit + budget.reserve
                        > budget.context_tokens
                    ):
                        raise BudgetExceededError(
                            "Das aktualisierte Eingabebudget lässt zu wenig Antwortkontext."
                        )
                    job = job.model_copy(update={"attempts": job.attempts + 1})
                    self.publish_job(job)
                    record(
                        "job.budgets",
                        effective_input_tokens=job.effective_input_limit,
                        effective_output_tokens=job.effective_output_limit,
                        context_tokens=budget.context_tokens,
                        context_reserve_tokens=budget.reserve,
                    )
                    try:
                        with (
                            diagnostic_context(
                                job_attempt=job.attempts,
                                retry_attempt=attempt + 1,
                            ),
                            operation(
                                "structured.attempt",
                                job_id=job_id,
                                kind=kind,
                                model=self.model,
                                attempt=job.attempts,
                                job_attempt=job.attempts,
                                retry_attempt=attempt + 1,
                                timeout_seconds=task_timeout(
                                    self.options["reasoning_effort"], task=kind
                                ),
                                input_bytes=job.input_utf8_bytes,
                                **self.options,
                            ),
                        ):
                            answer = await isolated_json_call(
                                self.client,
                                self.model,
                                kind,
                                payload,
                                prompt,
                                prompt_schema(response_model),
                                usage=usage,
                                observe_input=lambda value: budget.observe_input(estimate, value),
                                **self.options,
                            )
                        break
                    except Exception as error:  # noqa: BLE001 — sanitize external SDK failures at the boundary
                        record_failure(error, failure_origin="provider")
                        self.assert_current()
                        text = str(error).casefold()
                        category = (
                            "rate_limit"
                            if "429" in text or "rate limit" in text
                            else "transient"
                            if transient_error(error, ambient=ambient)
                            else "provider"
                        )
                        job = job.model_copy(update={"provider_error_category": category})
                        if attempt == 2 or not transient_error(error, ambient=ambient):
                            from app.adapters.outbound.copilot.copilot_adapter import friendly_error

                            reason = provider_failure_reason(error, ambient=ambient)
                            exhaustion = (
                                "sdk_reported_exhausted"
                                if sdk_retry_budget_exhausted(error)
                                else "application_attempt_limit"
                                if attempt == 2
                                else "not_observed"
                            )
                            provider_error = ProviderTaskError(
                                friendly_error(error),
                                recoverable_for_item=True,
                                provider_failure_reason=reason,
                                retry_exhaustion=exhaustion,
                            )
                            record(
                                "provider.failure_scope",
                                provider_error_category=reason,
                                disposition="recoverable_item"
                                if provider_error.recoverable_for_item
                                else "fatal_run",
                                retry_source=exhaustion,
                            )
                            raise link_failure(provider_error, error) from None
                        delay = retry_delay(error, attempt)
                        record(
                            "retry.scheduled",
                            job_id=job_id,
                            kind=kind,
                            attempt=job.attempts,
                            job_attempt=job.attempts,
                            retry_attempt=attempt + 1,
                            delay_seconds=delay,
                        )
                        self._cooldown_until = max(self._cooldown_until, time.monotonic() + delay)
                        self.publish_job(job)
            self.assert_current()
            text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
            job = job.model_copy(
                update={
                    "output_tokens_bound": budget.count(text),
                    "output_utf8_bytes": token_upper_bound(text),
                    "runtime_seconds": time.perf_counter() - started,
                    **usage,
                }
            )
            if output_exceeds_budget(
                text,
                tokens=job.effective_output_limit,
                byte_limit=prompt_limits.get("max_output_utf8_bytes"),
                policy=budget.output_policy,
                strategy=budget.strategy,
                observed=job.response_tokens,
                incomplete=job.provider_output_incomplete,
            ):
                raise _response_failure(
                    IncompleteTaskError(
                        "Die vollständige Modellantwort überschreitet das Ausgabebudget; sie wurde nicht gekürzt oder übernommen."
                    ),
                    "output_incomplete" if job.provider_output_incomplete else "output_budget",
                )
            try:
                result = response_model.model_validate_json(json_content(text))
            except ValidationError as error:
                attach_validation_details(error, response_model)
                job.validation_feedback = validation_feedback(error)
                record("validation.error", error=error, job_id=job_id, kind=kind)
                if any(
                    e["type"] == "json_invalid"
                    for e in error.errors(
                        include_input=False, include_context=False, include_url=False
                    )
                ):
                    record("validation.response_shape", kind=kind, **response_shape(text))
                    rejected = _response_failure(
                        TaskValidationError("Die Antwort enthält kein gültiges JSON-Paket."),
                        "json_invalid",
                    )
                else:
                    rejected = _response_failure(
                        TaskValidationError(
                            "Die vollständige Modellantwort entspricht nicht dem Ausgabeschema."
                        ),
                        "schema_invalid",
                    )
                raise link_failure(rejected, error) from None
            self.assert_current()
            if not result.complete and not partial:
                job.validation_feedback = [
                    {
                        "field": ["complete"],
                        "rule": "complete_required",
                        "reason": "Das gesamte übergebene Arbeitspaket muss vollständig geprüft werden.",
                    }
                ]
                failure = IncompleteTaskError if split_incomplete else TaskValidationError
                raise _response_failure(
                    failure("Das Modell meldet ein unvollständiges Arbeitspaket."),
                    "model_incomplete",
                )
            if validator:
                try:
                    repair = validator(result)
                    if isinstance(repair, CitationRepairPlan):
                        job.citation_repair = repair
                except (IncompleteTaskError, StaleTaskError, ProviderTaskError):
                    raise
                except ValueError as error:
                    attach_validation_details(error, response_model)
                    job.validation_feedback = getattr(error, "validation_feedback", None) or [
                        {
                            "field": ["response"],
                            "rule": "source_or_id_validation",
                            "reason": str(error),
                        }
                    ]
                    record("validation.error", error=error, job_id=job_id, kind=kind)
                    raise link_failure(
                        _response_failure(TaskValidationError(str(error)), "source_validation"),
                        error,
                    ) from None
            job = job.model_copy(update={"result": result.model_dump(), "status": "completed"})
            self.publish_job(job)
            self.provider_successes += 1
            record("job.completed", job_attempt=job.attempts)
            self.used_jobs.append(job_id)
            return result, job_id
        except BaseException as error:
            record(
                "job.error",
                error=error,
                job_id=job_id,
                kind=kind,
                **(cancellation_metadata() if isinstance(error, asyncio.CancelledError) else {}),
            )
            status = (
                "cancelled"
                if isinstance(error, (asyncio.CancelledError, PauseRequested))
                else "failed"
            )
            response_failure = getattr(error, "response_failure_reason", None)
            error._response_job_id = job.id
            if response_failure not in _RESPONSE_CAPTURE_STAGES:
                response_failure = None
            job = job.model_copy(
                update={
                    "status": status,
                    "result": None,
                    "error": "Arbeitspaket abgebrochen."
                    if status == "cancelled"
                    else "Arbeitspaket nicht vollständig validiert.",
                    "provider_error_category": "incomplete"
                    if isinstance(error, IncompleteTaskError)
                    else "validation"
                    if isinstance(error, TaskValidationError)
                    else job.provider_error_category,
                    "response_failure_reason": response_failure,
                    "runtime_seconds": time.perf_counter() - started,
                    **usage,
                }
            )
            try:
                self.publish_job(job)
            except StaleTaskError:
                pass
            capture_stage = _RESPONSE_CAPTURE_STAGES.get(job.response_failure_reason)
            if capture_stage:
                from app.infrastructure.diagnostics.diagnostic_capture import (
                    capture_invalid_response,
                )

                error._response_job_id = job.id
                self._rejected_answers[job.id] = text
                capture = await capture_invalid_response(
                    getattr(self.store, "directory", None),
                    project.id,
                    job,
                    text,
                    failure_stage=capture_stage,
                )
                record("validation.capture", **capture)
            raise
