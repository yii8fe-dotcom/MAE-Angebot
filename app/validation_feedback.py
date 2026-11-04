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
