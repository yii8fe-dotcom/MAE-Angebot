"""calibrated-v2 follows measured provider token densities with a safety margin."""

import asyncio
import math

from app.budgeting import CALIBRATED_V2_BYTES_PER_TOKEN, estimate_tokens
from app.demo import create_demo
from app.engine import Engine
from app.models import StartRequest
from app.store import ProjectStore

# Lowest characters per provider token over 153 single calls of two live runs.
LOWEST_OBSERVED_CHARS_PER_TOKEN = 3.25

SAMPLES = [
    "Die Taktzeit der Linie muss im Automatikbetrieb höchstens 18 Sekunden betragen.",
    '{"id":"e12","text":"82 s inklusive Be- und Entladen","cell":"r2c2","row_label":"Taktzeit"}',
    "Prüföl 40 °C ± 2 K · Schalldruckpegel ≤ 75 dB(A) · Ölnebelabsaugung integriert",
]


def test_v2_never_estimates_fewer_tokens_than_the_densest_observed_text():
    for text in SAMPLES:
        assert estimate_tokens(text, "calibrated-v2") >= len(text) / LOWEST_OBSERVED_CHARS_PER_TOKEN
        assert estimate_tokens(text, "calibrated-v2") == math.ceil(
            len(text.encode("utf-8")) / CALIBRATED_V2_BYTES_PER_TOKEN
        )


def test_v2_is_far_closer_than_v1_which_overstated_prompts_more_than_twice():
    text = " ".join(SAMPLES) * 50
    v1, v2 = estimate_tokens(text, "calibrated-v1"), estimate_tokens(text, "calibrated-v2")
    assert v2 < v1 / 1.7


def test_new_runs_use_v2_and_switching_keeps_saved_results(tmp_path, monkeypatch):
    from test_vision import FakeClient

    assert StartRequest(mode="demo").budget_strategy == "calibrated-v2"
    project = create_demo()
    store = ProjectStore(tmp_path)
    engine = Engine(store, demo_delay=0)

    async def run(request):
        engine.start(project, request)
        await engine.tasks[project.id]

    asyncio.run(run(StartRequest(mode="demo")))
    project.results.pop()  # leave one pair open so the analysis can be resumed
    saved = [r.model_copy(deep=True) for r in project.results]
    monkeypatch.setattr("app.engine.new_client", lambda: FakeClient())

    async def nothing(*_args, **_kwargs):
        return False

    monkeypatch.setattr("app.engine.prepare_documents", nothing)
    copilot = {"mode": "copilot", "model": "test-vision", "consent": True}
    # A Copilot run under the former estimate; its findings are saved.
    asyncio.run(run(StartRequest(**copilot, budget_strategy="calibrated-v1")))
    project.results = [r.model_copy(deep=True) for r in saved]
    project.run.status = "paused"
    before = [r.model_dump() for r in project.results]
    # Resuming with today's default changes only the estimate.
    asyncio.run(run(StartRequest(**copilot)))
    assert project.run.budget_strategy == "calibrated-v2"
    # A different packing estimate changes no judgment; saved results remain.
    assert [r.model_dump() for r in project.results] == before
