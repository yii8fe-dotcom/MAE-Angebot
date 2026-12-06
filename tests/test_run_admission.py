"""An analysis and the connection test never use the Copilot connection at the same time."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.adapters.inbound.api import analysis
from app.adapters.outbound.copilot.connection_test import connection_test
from app.domain.models import StartRequest


def test_analysis_start_waits_for_a_running_connection_test(monkeypatch):
    started = []

    async def settle():
        return None

    engine = SimpleNamespace(settle=settle, start=lambda project, body: started.append(body))
    store = SimpleNamespace(get=lambda _id: SimpleNamespace(id="p"))
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(engine=engine, store=store))
    )
    monkeypatch.setattr(analysis, "configured", lambda: True)

    async def scenario():
        pending = asyncio.get_running_loop().create_future()
        monkeypatch.setattr(connection_test, "task", pending)
        body = StartRequest(mode="copilot", model="m", consent=True, consent_scope="once")
        with pytest.raises(HTTPException) as refused:
            await analysis.start("p", body, request)
        assert refused.value.status_code == 409
        assert not started
        pending.set_result(None)
        await analysis.start("p", body, request)
        assert started == [body]

    asyncio.run(scenario())
