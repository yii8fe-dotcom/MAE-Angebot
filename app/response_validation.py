"""Transport normalization and content checks, independent of domain judgments."""

import json
import re
from typing import Annotated

from pydantic import AfterValidator, Field


def nonempty(value: str) -> str:
    if not value.strip():
        raise ValueError("Erforderlicher Inhalt darf nicht nur aus Leerraum bestehen.")
    return value


RequiredText = Annotated[str, Field(min_length=1), AfterValidator(nonempty)]


_FENCE = r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```"
_MAX_JSON_STARTS = 64


def json_content(text: str) -> str:
    """The one JSON value of an answer; never repair or rewrite its contents.

    Accepts plain JSON, one entire fenced block, or exactly one JSON object or array
    surrounded by prose or inside a single fence. Two candidate values are ambiguous:
    the text is then returned unchanged and fails as invalid JSON.
    """
    match = re.fullmatch(r"\s*" + _FENCE + r"\s*", text, re.DOTALL)
    if match:
        return match.group(1)
    if _parses(text):
        return text
    blocks = [b for b in re.findall(_FENCE, text, re.DOTALL) if _parses(b)]
    if len(blocks) == 1:
        return blocks[0]
    values = json_values(text)
    return values[0] if len(values) == 1 else text


def _parses(text):
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def json_values(text: str) -> list[str]:
    """Non-empty top-level JSON objects/arrays embedded in `text`, as original substrings.

    The first bracket of the text must open a complete value; otherwise nothing is
    found, so a broken answer never yields one of its inner objects as "the" answer.
    """
    decoder, values, cursor, attempts = json.JSONDecoder(), [], 0, 0
    while attempts < _MAX_JSON_STARTS:
        starts = [i for i in (text.find("{", cursor), text.find("[", cursor)) if i >= 0]
        if not starts:
            break
        start = min(starts)
        attempts += 1
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            if not values:
                return []
            cursor = start + 1
            continue
        if isinstance(value, (dict, list)) and value:
            values.append(text[start:end])
        cursor = end
    return values


def response_shape(text: str) -> dict:
    """Structure of a rejected answer for diagnostics; never its content."""
    stripped = text.strip()
    if not stripped:
        start = "empty"
    elif stripped.startswith("```"):
        start = "fence"
    else:
        start = {"{": "object", "[": "array"}.get(stripped[0], "text")
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    ends = [i for i in (text.rfind("}"), text.rfind("]")) if i >= 0]
    shape = {
        "response_chars": len(text),
        "response_start": start,
        "fenced_blocks": len(re.findall(_FENCE, text, re.DOTALL)),
        "leading_chars": min(starts) if starts else len(text),
        "trailing_chars": len(text) - max(ends) - 1 if ends else len(text),
        "json_values": len(json_values(text)),
    }
    try:
        value = json.loads(json_content(text))
    except ValueError as error:
        message = re.sub(r"[^A-Za-z0-9]+", "_", getattr(error, "msg", "")).strip("_")
        shape["json_error"] = message[:80] or "invalid"
        if isinstance(error, json.JSONDecodeError) and error.doc:
            shape["json_error_permille"] = round(1000 * error.pos / len(error.doc))
        return shape
    if isinstance(value, dict):
        keys = {k if re.fullmatch(r"[A-Za-z0-9_]{1,40}", k) else "other" for k in value}
        shape["top_level_keys"] = ":".join(sorted(keys))[:160] or "none"
    else:
        shape["top_level_keys"] = type(value).__name__
    return shape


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
