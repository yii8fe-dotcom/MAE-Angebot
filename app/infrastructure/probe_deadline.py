"""Time budgets of the support probes and a watchdog that tags its own cancellation.

Shared by the connection test, the provider probe and the job diagnosis.
"""

import asyncio

from app.infrastructure.diagnostics import diagnostics

STARTUP_SECONDS = 45
CLEANUP_SECONDS = 20


class ProbeFailure(RuntimeError):
    def __init__(self, code):
        super().__init__("Synthetic provider probe could not complete")
        self.probe_code = code


async def deadline(awaitable, seconds, scope, *, cleanup=False):
    """Tag our diagnostic watchdog before its existing task cancellation occurs."""
    task = asyncio.current_task()
    expired = False
    escalation = None

    def force_expire():
        diagnostics.mark_cancellation(
            task, "timeout", attribution="diagnostic_probe_cleanup_escalation", source_scope=scope
        )
        task.cancel()

    def expire():
        nonlocal expired, escalation
        expired = True
        diagnostics.mark_cancellation(
            task, "timeout", attribution="diagnostic_probe_budget", source_scope=scope
        )
        task.cancel()
        if cleanup:
            # stop_client catches the first cancellation to try force_stop.
            # Bound that fallback too without changing production shutdown.
            escalation = asyncio.get_running_loop().call_later(min(1, seconds), force_expire)

    handle = asyncio.get_running_loop().call_later(
        max(0, seconds - 1) if cleanup else seconds, expire
    )
    try:
        value = await awaitable
        if expired:
            raise ProbeFailure(scope + "_deadline")
        return value
    except asyncio.CancelledError:
        if expired:
            raise ProbeFailure(scope + "_deadline") from None
        raise
    finally:
        handle.cancel()
        if escalation is not None:
            escalation.cancel()
