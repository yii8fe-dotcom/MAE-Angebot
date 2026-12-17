"""Budgets, timeouts and session settings MAE chooses for a model call.

Rules of this application, independent of any provider: the provider adapter only
reports the model's limits (see ModelProvider.model_limits).
"""

from app.infrastructure.budgeting import DEFAULT_BUDGET_STRATEGY, capped_input_tokens


def positive(value):
    return value if type(value) is int and value > 0 else None


def session_options(run, *, reader=False):
    prefix = "reader_" if reader else ""
    return {
        "reasoning_effort": getattr(run, prefix + "reasoning_effort", None),
        "context_tier": getattr(run, prefix + "context_tier", "default"),
    }


def role_choice(run, role):
    """Model and session settings for "mapping" or "scoring"; without an own model the
    evaluation model with its settings applies."""
    model = getattr(run, role + "_model", None)
    if not model:
        return run.model, session_options(run)
    return model, {
        "reasoning_effort": getattr(run, role + "_reasoning_effort"),
        "context_tier": getattr(run, role + "_context_tier"),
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


def resolve_budgets(
    limits,
    requested_input=None,
    requested_output=None,
    reserve=8192,
    *,
    strategy=DEFAULT_BUDGET_STRATEGY,
):
    """Resolve requested ceilings without changing the chosen model/effort/tier."""
    output = output_budget(limits, requested_output)
    context = positive(limits.get("context_tokens"))
    if context is None:
        raise ValueError(
            "Der Provider meldet keinen nutzbaren Gesamtkontext für die gewählte Kontextstufe. "
            "Bitte die Modellinformationen aktualisieren; es wird keine Ersatzgrenze verwendet."
        )
    maximum = min(
        context - reserve - 1,
        positive(limits.get("max_prompt_tokens")) or context,
    )
    if requested_input is not None:
        maximum = min(maximum, requested_input)
    if maximum <= 0:
        raise ValueError("Die Modellgrenzen bieten nicht genügend Platz für Ausgabe und Reserve.")
    return {
        "context_tokens": context,
        "job_input_tokens": capped_input_tokens(maximum, strategy),
        "output_tokens": output,
        "context_reserve_tokens": reserve,
        "provider_input_tokens": limits.get("max_prompt_tokens"),
        "provider_output_tokens": limits["max_output_tokens"],
        "limits_source": "copilot-model-metadata",
    }
