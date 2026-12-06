"""The connection test asks for long, silent reasoning with a small input and answer."""

import re
from types import SimpleNamespace

from app.adapters.outbound.copilot.connection_test import (
    CHAIN_STEPS,
    probe_options,
    synthetic_prompt,
)


def model(efforts):
    return SimpleNamespace(
        id="m",
        name="Model",
        capabilities=SimpleNamespace(supports=SimpleNamespace(vision=False), limits=None),
        billing=None,
        supported_reasoning_efforts=efforts,
        default_reasoning_effort=None,
    )


def test_prompt_requires_a_long_dependent_chain_with_a_small_answer():
    prompt = synthetic_prompt()
    rows = [line for line in prompt.splitlines() if re.fullmatch(r"\d{3} \d{3} \d{3}", line)]
    assert len(rows) == 1000 and CHAIN_STEPS == 300
    assert f"Visit exactly {CHAIN_STEPS} rows" in prompt
    assert "do not estimate" in prompt and 'Return only {"cost": integer}' in prompt
    assert len(prompt.encode()) < 30_000
    # Each run uses a fresh permutation, so the second transport cannot reuse a cache.
    assert synthetic_prompt() != prompt


def test_probe_prefers_high_reasoning_where_offered():
    chosen = {"reasoning_effort": "low", "context_tier": "default"}
    assert (
        probe_options(model(["low", "medium", "high", "xhigh"]), chosen)["reasoning_effort"]
        == "high"
    )
    assert probe_options(model(["low", "xhigh"]), chosen)["reasoning_effort"] == "xhigh"
    assert probe_options(model([]), chosen) == chosen
