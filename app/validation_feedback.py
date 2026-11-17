"""Precise semantic feedback for the single correction attempt; rules stay unchanged."""


def invalid_field(message, *path, rule="semantic_validation", model_reason=None):
    error = ValueError(message)
    error.validation_feedback = [
        {"field": list(path), "rule": rule, "reason": model_reason or message}
    ]
    return error


def prefix_feedback(error, *path):
    for item in getattr(error, "validation_feedback", []):
        item["field"] = [*path, *item["field"]]


MAX_FEEDBACK_ITEMS = 50


def combine_errors(errors):
    """One rejection that lists every independent violation.

    The single correction round can only repair what it is told about. Reporting
    only the first bad quote of a large packet makes the correction fail on the
    next one, although every rule stays exactly as strict.
    """
    feedback = [
        item
        for error in errors
        for item in getattr(error, "validation_feedback", None)
        or [{"field": ["response"], "rule": "source_or_id_validation", "reason": str(error)}]
    ]
    combined = ValueError(str(errors[0]))
    combined.validation_feedback = feedback[:MAX_FEEDBACK_ITEMS]
    if len(feedback) > MAX_FEEDBACK_ITEMS:
        combined.validation_feedback.append(
            {
                "field": ["response"],
                "rule": "additional_violations",
                "reason": f"{len(feedback) - MAX_FEEDBACK_ITEMS} further violations of the "
                "rules above are not listed. Check every item against the same rules.",
            }
        )
    return combined
