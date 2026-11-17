"""Account-specific model choices and session settings from the official SDK."""

import os


def positive(value):
    return value if type(value) is int and value > 0 else None


def model_limits(model, context_tier="default"):
    limits = getattr(getattr(model, "capabilities", None), "limits", None)
    context = positive(getattr(limits, "max_context_window_tokens", None))
    prompt = positive(getattr(limits, "max_prompt_tokens", None))
    output = positive(getattr(limits, "max_output_tokens", None))
    prices = getattr(getattr(model, "billing", None), "token_prices", None)
    if context_tier == "long_context":
        prices = getattr(prices, "long_context", None)
        # The ordinary limits do not describe the extended window.
        context = prompt = None
    tier_prompt = positive(getattr(prices, "max_prompt_tokens", None)) or positive(
        getattr(prices, "context_max", None)
    )
    if tier_prompt:
        prompt = min(prompt, tier_prompt) if prompt else tier_prompt
        # Both SDK pricing fields describe INPUT tokens, not the total window.
        # Never widen a smaller explicit total-context limit through that inference.
        inferred_context = tier_prompt + output if output else None
        if inferred_context:
            context = min(context, inferred_context) if context else inferred_context
    return {"context_tokens": context, "max_prompt_tokens": prompt, "max_output_tokens": output}


AUTO_MODEL = "auto"
# Copilot's Auto routing (the only choice on Student plans) reports no limits. It may
# route to smaller models, so these bounds stay well below their context windows.
# Oversized work is split by the regular budget logic; nothing is truncated.
AUTO_LIMITS = {"context_tokens": 80_000, "max_prompt_tokens": 64_000, "max_output_tokens": 8_192}
AUTO_LIMITS_SOURCE = "conservative-auto-defaults"


def work_limits(model, context_tier="default"):
    """Limits for actual work: provider metadata, or conservative bounds for bare Auto."""
    limits = model_limits(model, context_tier)
    if getattr(model, "id", None) == AUTO_MODEL and not any(limits.values()):
        return {**AUTO_LIMITS, "source": AUTO_LIMITS_SOURCE}
    return limits


def model_choice(model):
    supports = getattr(getattr(model, "capabilities", None), "supports", None)
    prices = getattr(getattr(model, "billing", None), "token_prices", None)
    tiers = ["default"]
    if (
        "long_context" in (getattr(model, "supported_context_tiers", None) or [])
        or getattr(prices, "long_context", None) is not None
    ):
        tiers.append("long_context")
    notices = [
        message.message
        for key in ("info_messages", "warning_messages")
        for message in (getattr(model, key, None) or [])
        if message.message
    ]
    retention = getattr(getattr(model, "warning_text", None), "data_retention", None)
    if retention:
        notices.append(retention)
    return {
        "id": model.id,
        "name": model.name,
        "vision": getattr(supports, "vision", None),
        "supported_reasoning_efforts": getattr(model, "supported_reasoning_efforts", None) or [],
        "default_reasoning_effort": getattr(model, "default_reasoning_effort", None),
        "context_tiers": [{"id": tier, **model_limits(model, tier)} for tier in tiers],
        "notices": notices,
        **model_limits(model),
    }


async def available_models(client):
    # The high-level list_models() currently drops context tiers and tier limits.
    from copilot.generated.rpc import ModelsListRequest

    result = await client.rpc.models.list(
        ModelsListRequest(git_hub_token=os.environ.get("COPILOT_GITHUB_TOKEN"))
    )
    return {
        model.id: model
        for model in result.models
        if not model.policy or getattr(model.policy.state, "value", model.policy.state) == "enabled"
    }


def session_options(run, *, reader=False):
    prefix = "reader_" if reader else ""
    return {
        "reasoning_effort": getattr(run, prefix + "reasoning_effort", None),
        "context_tier": getattr(run, prefix + "context_tier", "default"),
    }


def task_timeout(reasoning_effort, *, vision=False, task=None):
    """Bound maximum-effort work without cutting off long PDF/JSON reasoning.

    A real Luna/max supplier page exceeded the former 150-second vision deadline.
    Cancellation still aborts the awaited SDK call immediately at every effort.
    This execution limit does not alter prompts or invalidate validated evidence.
    """
    return 600 if reasoning_effort == "max" or task else 150 if vision else 120


def output_budget(limits, requested=None):
    """None means the provider maximum, never an application default ceiling."""
    maximum = positive(limits.get("max_output_tokens"))
    if maximum is None:
        raise ValueError(
            "Der Provider meldet keine nutzbare Ausgabegrenze. "
            "Bitte die Modellinformationen aktualisieren; es wird keine Ersatzgrenze verwendet."
        )
    if requested is not None and (positive(requested) is None or requested > maximum):
        raise ValueError(
            "Das Ausgabebudget überschreitet die gemeldete Modellgrenze oder ist ungültig."
        )
    return maximum if requested is None else requested


# Answer space every call keeps free when the provider maximum applies. Measured
# comparison packets of ten requirements needed about 1-3k output tokens including
# reasoning; 32k leaves room for high reasoning effort without starving the input.
DEFAULT_OUTPUT_RESERVE = 32_768


def output_reserve(output, requested=None):
    """An explicit output budget is reserved in full; otherwise up to 32k of the maximum."""
    return output if requested is not None else min(output, DEFAULT_OUTPUT_RESERVE)


def output_capabilities(max_output_tokens):
    """Session options that pass the answer limit to the provider runtime."""
    if not positive(max_output_tokens):
        return {}
    from copilot import ModelCapabilitiesOverride, ModelLimitsOverride

    return {
        "model_capabilities": ModelCapabilitiesOverride(
            limits=ModelLimitsOverride(max_output_tokens=max_output_tokens)
        )
    }


def resolve_budgets(limits, requested_input=250_000, requested_output=None, reserve=8192):
    """Resolve requested ceilings without changing the chosen model/effort/tier.

    The input ceiling leaves both the context reserve and an explicit answer reserve
    free, so a full prompt can never squeeze the response below that reserve.
    """
    output = output_budget(limits, requested_output)
    answer = output_reserve(output, requested_output)
    context = positive(limits.get("context_tokens"))
    if context is None:
        raise ValueError(
            "Der Provider meldet keinen nutzbaren Gesamtkontext für die gewählte Kontextstufe. "
            "Bitte die Modellinformationen aktualisieren; es wird keine Ersatzgrenze verwendet."
        )
    maximum = min(
        requested_input,
        250_000,
        context - reserve - answer - 1,
        positive(limits.get("max_prompt_tokens")) or context,
    )
    if maximum <= 0:
        raise ValueError("Die Modellgrenzen bieten nicht genügend Platz für Ausgabe und Reserve.")
    return {
        "context_tokens": context,
        "job_input_tokens": maximum,
        "output_tokens": output,
        "output_reserve_tokens": answer,
        "context_reserve_tokens": reserve,
        "provider_input_tokens": limits.get("max_prompt_tokens"),
        "provider_output_tokens": limits["max_output_tokens"],
        "limits_source": limits.get("source", "copilot-model-metadata"),
    }


def validate_options(model, options):
    choice = model_choice(model)
    if (
        options["reasoning_effort"]
        and options["reasoning_effort"] not in choice["supported_reasoning_efforts"]
    ):
        raise ValueError(
            f"Für {model.name} ist die gewählte Effort-Stufe nicht verfügbar. Bitte die Modellliste aktualisieren und eine angebotene Stufe wählen."
        )
    if options["context_tier"] not in {tier["id"] for tier in choice["context_tiers"]}:
        raise ValueError(
            f"Für {model.name} ist das gewählte Kontextfenster nicht verfügbar. Bitte die Modellliste aktualisieren."
        )
