"""Small bounded pool. Workers return values; the caller publishes ordered stage state."""

import asyncio
import time
from dataclasses import dataclass
from uuid import uuid4

from app.infrastructure.budgeting import BudgetExceededError
from app.infrastructure.diagnostics.diagnostics import (
    cancellation_metadata,
    diagnostic_context,
    link_failure,
    mark_cancellation,
    original_error_ids,
    record,
    record_failure,
    task_diagnostic_context,
)


class PauseRequested(Exception):
    pass


@dataclass
class PoolOutcome:
    values: list
    failures: dict


class IncompletePoolError(ValueError):
    """Successful items are durable, but a stage cannot consume a partial map."""

    def __init__(self, completed_count, failed_count, not_started_count, stop_reason, errors):
        self.completed_count = completed_count
        self.failed_count = failed_count
        self.not_started_count = not_started_count
        self.stop_reason = stop_reason
        self.original_errors = tuple(errors[:16])
        self.omitted_error_count = max(0, failed_count - len(self.original_errors))
        super().__init__(
            f"Die Verarbeitungsstufe ist unvollständig: {completed_count} Arbeitspakete "
            f"erfolgreich, {failed_count} fehlgeschlagen, {not_started_count} nicht gestartet. "
            "Erfolgreich gespeicherte Aufträge werden beim Fortsetzen wiederverwendet."
        )


def _detach_item_tracebacks(error):
    """Keep recorded failure identities and feedback, not large source-frame locals."""
    pending, seen = [error], set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        pending.extend(
            item for item in (current.__cause__, current.__context__) if item is not None
        )
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        current.__traceback__ = None


async def bounded_map(
    items,
    operation,
    *,
    limit,
    paused=lambda: False,
    recoverable=None,
    provider_progress=None,
    allow_partial=False,
):
    """Return every ordered result or raise; item recovery is explicitly opt-in.

    A provider progress counter must advance only for fresh, validated, durably
    saved results. Cached items cannot establish recovery from a transport outage.
    """
    if not 1 <= limit <= 4:
        raise ValueError("Die Anzahl paralleler Textaufträge muss zwischen 1 und 4 liegen.")
    items = list(items)
    results = [None] * len(items)
    pending = iter(enumerate(items))
    completed = 0
    acquired = failed = failures_without_progress = 0
    progress = provider_progress() if provider_progress is not None else 0
    stop_reason = None
    pause_observed = False
    cancellation_observed = False
    enqueued = time.monotonic()
    parent_task = asyncio.current_task()
    pool_id = str(uuid4())
    fatal_failures = []
    original_errors = []
    item_errors = {}
    workers = []
    record("pool.enqueued", pool_id=pool_id, item_count=len(items), text_concurrency=limit)

    async def worker():
        nonlocal completed, acquired, failed, failures_without_progress, progress
        nonlocal stop_reason, pause_observed, cancellation_observed
        with diagnostic_context(_parent_task=parent_task, pool_id=pool_id):
            while not paused() and stop_reason is None:
                try:
                    index, item = next(pending)
                except StopIteration:
                    return
                acquired += 1
                with diagnostic_context(pool_item_index=index, _reset_task_context=True):
                    record("pool.item_acquired", wait_seconds=time.monotonic() - enqueued)
                    try:
                        # Cached or locally rejected work may otherwise never yield
                        # to HTTP cancellation, progress export or sibling workers.
                        await asyncio.sleep(0)
                        if paused():
                            raise PauseRequested()
                        results[index] = await operation(item)
                    except PauseRequested:
                        pause_observed = True
                        record("pool.item_paused")
                        return
                    except asyncio.CancelledError:
                        cancellation_observed = True
                        details = cancellation_metadata()
                        if details.get("source") == "unknown" and fatal_failures:
                            # TaskGroup has observed a peer failure. Simultaneous external
                            # cancellation cannot be ruled out through its public API.
                            details.update(
                                candidate_source="peer_failure",
                                attribution="taskgroup_failure_observed",
                                cause_error_ids=list(fatal_failures),
                            )
                        record("pool.item_cancelled", **task_diagnostic_context(), **details)
                        raise
                    except BaseException as error:
                        error_id = record_failure(
                            error, failure_origin="pool_worker", **task_diagnostic_context()
                        )
                        target = task_diagnostic_context()
                        if (
                            isinstance(error, Exception)
                            and recoverable is not None
                            and recoverable(error)
                        ):
                            failed += 1
                            item_errors[index] = error
                            response_failure = getattr(error, "response_failure_reason", None)
                            if len(original_errors) < 16:
                                original_errors.append(error)
                            record(
                                "failure.pool_item_deferred",
                                error=error,
                                error_id=error_id,
                                failed_count=failed,
                                disposition="recoverable_response_failure"
                                if response_failure
                                else "recoverable_item_failure",
                                **target,
                            )
                            current_progress = (
                                provider_progress() if provider_progress is not None else progress
                            )
                            if current_progress > progress:
                                failures_without_progress = 0
                                progress = current_progress
                            # A rejected response is an item failure, not proof that
                            # the service is unavailable. Only transport failures
                            # participate in the service circuit breaker.
                            if not response_failure and not isinstance(error, BudgetExceededError):
                                failures_without_progress += 1
                            if failures_without_progress >= max(limit, 3) and stop_reason is None:
                                stop_reason = "provider_failure_limit"
                                record(
                                    "failure.pool_dispatch_stopped",
                                    pool_id=pool_id,
                                    failed_count=failed,
                                    not_started_count=len(items) - acquired,
                                    stop_reason=stop_reason,
                                )
                            # Diagnostics above already captured the original stack.
                            # Ordered per-item failures still retain all rule feedback.
                            _detach_item_tracebacks(error)
                            continue
                        if error_id:
                            fatal_failures.extend(
                                i for i in original_error_ids(error) if i not in fatal_failures
                            )
                            del fatal_failures[16:]
                        record(
                            "pool.failure",
                            error_id=error_id,
                            origin_error_ids=list(fatal_failures),
                            **target,
                        )
                        # The existing raise hands the failure to TaskGroup, whose
                        # public contract cancels siblings. Record that application
                        # trigger before propagation; do not issue any extra cancel.
                        trigger = {
                            "cause_error_ids": list(fatal_failures),
                            "trigger_job_id": target.get("job_id"),
                            "trigger_job_execution_id": target.get("job_execution_id"),
                            "trigger_call_id": target.get("last_call_id"),
                            "trigger_operation_id": target.get("last_operation_id"),
                        }
                        for sibling in workers:
                            if sibling is not asyncio.current_task():
                                mark_cancellation(
                                    sibling,
                                    "peer_failure",
                                    error_id,
                                    attribution="taskgroup_failure_propagation",
                                    **trigger,
                                )
                        raise
                    completed += 1
                    current_progress = (
                        provider_progress() if provider_progress is not None else progress
                    )
                    if current_progress > progress:
                        failures_without_progress = 0
                        progress = current_progress
                    record("pool.item_completed")

    # At most limit tasks exist, regardless of the number of jobs. TaskGroup
    # cancels siblings on fatal failure or external cancellation. Selected item
    # failures remain inside the worker, so active siblings can finish and persist.
    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(min(limit, len(items))):
                workers.append(group.create_task(worker()))
    except ExceptionGroup as group:
        record("pool.failed", pool_id=pool_id, cause_error_ids=list(fatal_failures), error=group)
        error = group.exceptions[0]
        while isinstance(error, ExceptionGroup):
            error = error.exceptions[0]
        # Freeze all known origins before Python adds the containing group as
        # the unwrapped child's context, which would otherwise create a cycle.
        link_failure(error, group)
        raise error from None
    if pause_observed or cancellation_observed or paused():
        record("pool.paused", pool_id=pool_id, completed_count=completed, item_count=len(items))
        raise PauseRequested()
    if failed:
        if allow_partial and stop_reason is None:
            record(
                "pool.partial",
                pool_id=pool_id,
                completed_count=completed,
                failed_count=failed,
                item_count=len(items),
            )
            return PoolOutcome(results, item_errors)
        error = IncompletePoolError(
            completed,
            failed,
            len(items) - acquired,
            stop_reason or "item_failures",
            original_errors,
        )
        causes = ExceptionGroup("Fehlgeschlagene unabhängige Arbeitspakete", original_errors)
        link_failure(error, causes, omitted_relations=error.omitted_error_count)
        error.__cause__ = causes
        record(
            "failure.pool_incomplete",
            pool_id=pool_id,
            error=error,
            completed_count=completed,
            failed_count=failed,
            not_started_count=error.not_started_count,
            stop_reason=error.stop_reason,
            omitted_error_count=error.omitted_error_count,
        )
        raise error
    record("pool.completed", pool_id=pool_id, completed_count=completed, item_count=len(items))
    return PoolOutcome(results, {}) if allow_partial else results
