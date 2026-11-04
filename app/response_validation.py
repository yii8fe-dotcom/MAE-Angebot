"""Transport normalization and content checks, independent of domain judgments."""

import re
from typing import Annotated

from pydantic import AfterValidator, Field


def nonempty(value: str) -> str:
    if not value.strip():
        raise ValueError("Erforderlicher Inhalt darf nicht nur aus Leerraum bestehen.")
    return value


RequiredText = Annotated[str, Field(min_length=1), AfterValidator(nonempty)]


def json_content(text: str) -> str:
    """Unwrap one entire JSON code block; never repair or rewrite its contents."""
    match = re.fullmatch(r"\s*```(?:json)?[ \t]*\r?\n(.*?)\r?\n```\s*", text, re.DOTALL)
    return match.group(1) if match else text


def validation_feedback(error):
    """Machine-readable rules; rejected source text never enters diagnostic messages."""
    return [
        {
            "field": list(item["loc"]),
            "rule": item["type"],
            "reason": "Required content must not contain only whitespace."
            if item["msg"]
            == "Value error, Erforderlicher Inhalt darf nicht nur aus Leerraum bestehen."
            else item["msg"],
            "constraints": {
                k: v
                for k, v in item.get("ctx", {}).items()
                if isinstance(v, (str, int, float, bool))
            },
        }
        for item in error.errors(include_input=False, include_url=False)
    ]
