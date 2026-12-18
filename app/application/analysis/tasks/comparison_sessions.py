"""Supplier-scoped SDK conversations; durable calls, never a cross-session cache claim."""

import asyncio
import json
import math
import sys
import time
from contextlib import suppress
from uuid import uuid4

from app.application.analysis.prompts.prompt_registry import (
    COMPARE_BATCH,
    COMPARE_BATCH_RETRY,
    COMPARE_PART,
    SYSTEM,
    SYSTEM_POLICY_VERSION,
    prompt_version,
)
from app.application.analysis.retrieval import token_upper_bound
from app.application.analysis.tasks.live_activity import live_call
from app.application.analysis.tasks.task_failures import (
    ProviderTaskError,
    provider_failure_reason,
    retry_delay,
    sdk_retry_budget_exhausted,
    transient_error,
)
from app.application.analysis.tasks.task_prompts import prompt_schema
from app.application.ports import model_provider
from app.application.token_meter import usage_meter
from app.domain.evidence_models import ComparisonBatchResponse, ComparisonSessionRecord, EvidenceJob
from app.infrastructure.budgeting import BudgetExceededError
from app.infrastructure.diagnostics.diagnostics import job_scope, operation, record, record_failure
from app.infrastructure.fingerprint import fingerprint
from app.infrastructure.work_pool import PauseRequested


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class OfferBudgetExceeded(BudgetExceededError):
    """The fresh task fits only when its offer sources are removed."""


class SupplierConversation:
    """One sequential supplier worker. Results survive its ephemeral SDK connection."""

    def __init__(self, runner, supplier_id, documents, identity, *, part=None):
        self.runner = runner
        self.supplier_id = supplier_id
        self.documents = documents
        self.identity = identity
        self.part = part
        self.source_capacity = self.minimum_response = 0
        self.session = None
        self.receipt = None
        self.history = []
        self.observed_history_tokens = 0
        # Provider output per call: (total output tokens incl. reasoning, row count).
        self.output_observations = []
        self._event_sink = None
        self._meter = None

    @property
    def observed_output_per_requirement(self):
        """Average output per row; one-row calls carry a fixed reasoning overhead and
        are used only until a multi-row observation exists."""
        samples = [s for s in self.output_observations if s[1] > 1] or self.output_observations
        rows = sum(count for _, count in samples)
        return sum(tokens for tokens, _ in samples) / rows if rows else 0.0

    def _comparison_kind(self, correction):
        kind = "comparison_part" if self.part else "comparison_batch"
        return kind + "_correction" if correction else kind

    def _prompt(self, requirements, correction, errors, first):
        budget = self.runner.full_budget
        task = self._comparison_kind(correction)
        body = {
            "task": task,
            "instruction": COMPARE_BATCH_RETRY if correction else "Evaluate only this packet.",
        }
        if first:
            body["instruction"] = (COMPARE_PART if self.part else COMPARE_BATCH) + (
                "\n" + COMPARE_BATCH_RETRY if correction else ""
            )
            body["output_schema"] = prompt_schema(ComparisonBatchResponse)
        body["source_data"] = {"requirements": requirements}
        if correction:
            body["source_data"]["validation_errors"] = errors
        # A minimum representable answer, not an arbitrary output ceiling. Once
        # observed, include the provider's total output (including reasoning).
        minimum = budget.count(
            encoded(
                {
                    "results": [
                        {
                            "requirement_id": r["id"],
                            "complete": True,
                            "status": "not_evidenced",
                            "rationale": "?",
                            "evidence": [],
                            "clarification": "",
                            "requirement_issue": "",
                        }
                        for r in requirements
                    ]
                }
            )
        )
        # An estimate never demands more than the whole confirmed output budget.
        demand = max(
            minimum,
            min(
                budget.output_tokens,
                math.ceil(self.observed_output_per_requirement * len(requirements)),
            ),
        )
        return self._fit_prompt(body, first, demand)

    def _fit_prompt(self, body, first, demand):
        if first:
            body["source_data"] = {
                "supplier_id": self.supplier_id,
                **({"part": self.part} if self.part else {}),
                "offer_documents": self.documents,
                **body["source_data"],
            }
        try:
            return self._measure(body, first, demand)
        except BudgetExceededError as error:
            eligible = body["task"] == "criterion_evidence" or (
                body["task"] == "comparison_batch" and len(body["source_data"]["requirements"]) == 1
            )
            if not (first and eligible and self.documents and not self.part):
                raise
            empty = {**body, "source_data": {**body["source_data"], "offer_documents": []}}
            self._measure(empty, True, demand)
            raise OfferBudgetExceeded(
                "Das vollständige Angebot passt mit diesem Einzelauftrag nicht ins Budget."
            ) from error

    def _measure(self, body, first, demand):
        budget = self.runner.full_budget
        body["max_output_tokens"] = budget.output_tokens
        history = [] if first else self.history
        while True:
            prompt = encoded(body)
            whole = "\n".join(
                f"{m['role']}:\n{m['content']}"
                for m in [*history, {"role": "user", "content": prompt}]
            )
            input_bytes = token_upper_bound(SYSTEM + whole)
            estimate = budget.input_estimate_for_bytes(input_bytes)
            tokens = budget.adjusted_input(estimate)
            if not first and self.observed_history_tokens:
                tokens = max(
                    tokens,
                    self.observed_history_tokens + budget.adjusted_input(budget.count(prompt)),
                )
            if tokens > budget.input_tokens:
                raise BudgetExceededError(
                    "Der gesamte Sessionverlauf überschreitet das Eingabebudget."
                )
            available = min(
                budget.output_tokens,
                budget.context_tokens - tokens - budget.reserve,
            )
            if available < max(1, demand):
                raise BudgetExceededError("Für das Paket und die Antwort fehlt Sessionkontext.")
            if body["max_output_tokens"] <= available:
                self.minimum_response = demand
                self.source_capacity = (
                    min(
                        budget.input_tokens, budget.context_tokens - budget.reserve - max(1, demand)
                    )
                    - tokens
                )
                return (
                    prompt,
                    tokens,
                    available,
                    fingerprint([SYSTEM, history]),
                    estimate,
                    input_bytes,
                )
            body["max_output_tokens"] = available

    async def close(self, reason="complete", interrupted=False):
        session, receipt = self.session, self.receipt
        self.session = self.receipt = None
        self.history = []
        self.observed_history_tokens = 0
        try:
            if receipt:
                self.runner.assert_current()
                receipt.status = "interrupted" if interrupted else "closed"
                receipt.close_reason = reason
                self.runner.save()
        finally:
            if session:
                if interrupted:
                    with suppress(Exception):
                        await asyncio.wait_for(session.abort(), 5)
                with suppress(Exception):
                    await asyncio.wait_for(session.disconnect(), 5)

    async def _prepare(self, requirements, build_prompt):
        identifiers = {r["id"] for r in requirements}
        if (
            self.receipt
            and len(set(self.receipt.requirement_ids) | identifiers)
            > self.runner.project.run.comparison_session_limit
        ):
            await self.close("requirement_limit")
        if self.receipt:
            try:
                return build_prompt(False)
            except BudgetExceededError:
                # Only an overgrown history is solved by a fresh session. If the complete
                # first prompt does not fit either, the packet itself is too large: keep
                # this session and let the caller split the packet.
                fresh = build_prompt(True)
                await self.close("context_budget")
                return fresh
        # Verify the *complete* first prompt before opening an SDK session. A huge
        # offer must not cause endless empty sessions or a truncated fallback.
        return build_prompt(True)

    async def _open(self):
        from copilot.generated.rpc import PermissionDecisionReject

        # For the whole session: usage may arrive after its call has ended.
        meter = self._meter = usage_meter("analysis")

        def on_event(event):
            meter(event)
            if self._event_sink:
                self._event_sink(event)

        options = dict(
            model=self.runner.model,
            **model_provider().session_transport_options(self.runner.client, self.runner.model),
            **self.runner.options,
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
        try:
            self.session = await self.runner.client.create_session(**options)
        except Exception as error:
            error._comparison_provider_error = True
            raise
        self.receipt = ComparisonSessionRecord(
            id=str(uuid4()),
            supplier_id=self.supplier_id,
            run_id=self.runner.run_id,
            fingerprint=self.identity,
            sdk_session_id=getattr(self.session, "session_id", None),
            model=self.runner.model,
            **self.runner.options,
        )
        self.runner.assert_current()
        self.runner.project.analysis.comparison_sessions[self.receipt.id] = self.receipt
        self.runner.save()

    async def request(self, requirements, *, correction=False, errors=(), on_response=None):
        kind = self._comparison_kind(correction)
        return await self._request(
            kind,
            ComparisonBatchResponse,
            requirements,
            lambda first: self._prompt(requirements, correction, errors, first),
            on_response,
        )

    async def request_task(self, kind, instruction, source_data, response_model, minimum_response):
        """Send a different task using the originals already in this supplier's context."""

        return await self._request(
            kind,
            response_model,
            (),
            lambda first: self.task_prompt(
                kind, instruction, source_data, response_model, minimum_response, first
            ),
            None,
        )

    def task_prompt(self, kind, instruction, source_data, response_model, minimum_response, first):
        return self._fit_prompt(
            {
                "task": kind,
                "instruction": instruction,
                "output_schema": prompt_schema(response_model),
                "source_data": source_data,
            },
            first,
            self.runner.full_budget.count(encoded(minimum_response)),
        )

    async def _request(self, kind, response_model, requirements, build_prompt, on_response):
        """Transport retries are separate from the one content-correction request."""
        # Splits call this from inside their own `except` blocks.
        ambient = sys.exception()
        for attempt in range(3):
            self.runner.check_pause()
            await self.runner.wait_provider()
            async with self.runner._provider_slots:
                await self.runner.wait_provider()
                (
                    prompt,
                    tokens,
                    available,
                    history_hash,
                    estimate,
                    input_bytes,
                ) = await self._prepare(requirements, build_prompt)
                try:
                    if not self.session:
                        await self._open()
                    return await self._send(
                        requirements,
                        prompt,
                        tokens,
                        available,
                        history_hash,
                        estimate,
                        input_bytes,
                        kind,
                        response_model,
                        on_response,
                    )
                except (asyncio.CancelledError, PauseRequested):
                    await self.close("cancelled", interrupted=True)
                    raise
                except ProviderTaskError:
                    await self.close("provider_error", interrupted=True)
                    raise
                except Exception as error:
                    # Only SDK failures carry this marker. Never retry storage,
                    # stale revisions, local validation or programming errors.
                    if not getattr(error, "_comparison_provider_error", False):
                        raise
                    record_failure(error, failure_origin="provider")
                    await self.close("provider_error", interrupted=True)
                    if attempt < 2 and transient_error(error, ambient=ambient):
                        delay = retry_delay(error, attempt)
                        record("retry.scheduled", delay_seconds=delay, retry_attempt=attempt + 1)
                        self.runner._cooldown_until = max(
                            self.runner._cooldown_until, time.monotonic() + delay
                        )
                        continue
                    reason = provider_failure_reason(error, ambient=ambient)
                    raise ProviderTaskError(
                        model_provider().friendly_error(error),
                        recoverable_for_item=True,
                        provider_failure_reason=reason,
                        retry_exhaustion="sdk_reported_exhausted"
                        if sdk_retry_budget_exhausted(error)
                        else "application_attempt_limit"
                        if attempt == 2
                        else "not_observed",
                    ) from None

    async def _send(
        self,
        requirements,
        prompt,
        tokens,
        available,
        history_hash,
        estimate,
        input_bytes,
        kind,
        response_model,
        on_response,
    ):
        job = EvidenceJob(
            id=kind + ":" + str(uuid4()),
            kind=kind,
            fingerprint=fingerprint(
                [self.identity, history_hash, prompt_version(kind), SYSTEM_POLICY_VERSION, prompt]
            ),
            prompt=prompt,
            prompt_sha256=fingerprint([SYSTEM, prompt]),
            model=self.runner.model,
            **self.runner.options,
            task_version=prompt_version(kind),
            system_policy_version=SYSTEM_POLICY_VERSION,
            output_schema_hash=fingerprint(prompt_schema(response_model)),
            source_fingerprint=self.identity,
            supplier_id=self.supplier_id,
            session_id=self.receipt.id,
            session_call_index=len(self.receipt.job_ids) + 1,
            history_fingerprint=history_hash,
            requirement_ids=[r["id"] for r in requirements],
            is_correction=kind.endswith("_correction"),
            input_tokens_bound=tokens,
            input_utf8_bytes=input_bytes,
            effective_input_limit=self.runner.full_budget.input_tokens,
            effective_output_limit=available,
            budget_strategy=self.runner.full_budget.strategy,
            output_budget_policy=self.runner.full_budget.output_policy,
            attempts=1,
        )
        self.receipt.requirement_ids = list(
            dict.fromkeys([*self.receipt.requirement_ids, *job.requirement_ids])
        )
        self.receipt.job_ids.append(job.id)
        self.runner.publish_job(job)
        started = time.perf_counter()
        last_input = 0
        configuration_mismatch = False
        usage_events = 0
        with (
            job_scope(job.id, str(uuid4()), kind=kind, model=self.runner.model),
            operation(
                "structured.call",
                kind=kind,
                model=self.runner.model,
                session_id=self.receipt.sdk_session_id or self.receipt.id,
                timeout_seconds=600,
                input_bytes=job.input_utf8_bytes,
                **self.runner.options,
            ) as call,
            live_call(
                kind,
                {"supplier_id": self.supplier_id, "requirement_ids": job.requirement_ids},
                input_bytes=job.input_utf8_bytes,
            ) as live,
        ):

            def on_event(event):
                nonlocal last_input, configuration_mismatch, usage_events
                call.on_sdk_event(event)
                live.on_sdk_event(event)
                name = getattr(getattr(event, "type", None), "value", getattr(event, "type", None))
                if name in {
                    "session.compaction_start",
                    "session.compaction_complete",
                    "session.truncation",
                }:
                    job.context_lost = True
                if name != "assistant.usage":
                    return
                data = getattr(event, "data", None)
                usage_events += 1
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "reasoning_tokens",
                    "cache_read_tokens",
                    "cache_write_tokens",
                ):
                    value = getattr(data, key, None)
                    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
                        setattr(job, key, (getattr(job, key) or 0) + int(value))
                        if key == "input_tokens":
                            last_input = int(value)
                            self.runner.full_budget.observe_input(estimate, last_input)
                job.reported_model = getattr(data, "model", None) or job.reported_model
                job.reported_reasoning_effort = (
                    getattr(data, "reasoning_effort", None) or job.reported_reasoning_effort
                )
                configuration_mismatch |= bool(
                    (job.reported_model and job.reported_model != self.runner.model)
                    or (
                        job.reported_reasoning_effort
                        and self.runner.options.get("reasoning_effort")
                        and job.reported_reasoning_effort != self.runner.options["reasoning_effort"]
                    )
                )
                output, reasoning = (
                    getattr(data, "output_tokens", None),
                    getattr(data, "reasoning_tokens", None),
                )
                job.response_tokens = (
                    output - reasoning
                    if (
                        usage_events == 1
                        and type(output) is int
                        and type(reasoning) is int
                        and 0 <= reasoning <= output
                    )
                    else None
                )
                if getattr(data, "finish_reason", None) in {
                    "length",
                    "max_tokens",
                    "max_output_tokens",
                    "content_filter",
                }:
                    job.provider_output_incomplete = True

            self._event_sink = on_event
            self._meter.begin(kind)
            try:
                record("job.lifecycle", disposition="new", prior_attempts=0)
                record(
                    "job.budgets",
                    effective_input_tokens=job.effective_input_limit,
                    effective_output_tokens=available,
                    context_tokens=self.runner.full_budget.context_tokens,
                    context_reserve_tokens=self.runner.full_budget.reserve,
                )
                try:
                    with operation("send_and_wait", timeout_seconds=600):
                        answer = await asyncio.wait_for(
                            self.session.send_and_wait(prompt, timeout=600), 600
                        )
                except Exception as error:
                    error._comparison_provider_error = True
                    raise
                self.runner.assert_current()
                content = getattr(getattr(answer, "data", None), "content", None)
                job.response_text = content if isinstance(content, str) else ""
                live.answer(job.response_text)
                job.output_utf8_bytes = token_upper_bound(job.response_text)
                job.output_tokens_bound = self.runner.full_budget.count(job.response_text)
                job.runtime_seconds = time.perf_counter() - started
                self.history.extend(
                    [
                        {"role": "user", "content": prompt},
                        {"role": "assistant", "content": job.response_text},
                    ]
                )
                # The history carries the visible answer, not hidden reasoning tokens,
                # which the provider may report inside output_tokens but does not resend.
                # Keep the provider measurement, bounded by the answer's UTF-8 size: a
                # visible token covers at least one byte.
                reported = (
                    job.response_tokens
                    if job.response_tokens is not None
                    else job.output_tokens
                    if job.output_tokens is not None
                    else job.output_tokens_bound
                )
                visible = min(reported, token_upper_bound(job.response_text))
                self.observed_history_tokens = last_input + visible if last_input else 0
                if job.output_tokens and requirements:
                    self.output_observations.append((job.output_tokens, len(requirements)))
                if configuration_mismatch:
                    raise ProviderTaskError(
                        "Der Provider bestätigt eine andere Modellkonfiguration."
                    )
                # Save raw delivery first, then validate/publish rows while the
                # same diagnostic job is still open. SDK delivery is not completion.
                self.runner.publish_job(job.model_copy())
                if on_response:
                    on_response(job)
                self.runner.provider_successes += 1
                return job
            except BaseException as error:
                job.status = (
                    "cancelled"
                    if isinstance(error, (asyncio.CancelledError, PauseRequested))
                    else "failed"
                )
                job.error = (
                    "Vergleichsaufruf abgebrochen."
                    if job.status == "cancelled"
                    else "Vergleichsaufruf fehlgeschlagen."
                )
                job.runtime_seconds = time.perf_counter() - started
                record("job.error", error=error)
                self.runner.publish_job(job.model_copy())
                raise
            finally:
                self._event_sink = None
