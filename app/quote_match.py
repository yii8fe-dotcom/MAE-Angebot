"""Tolerant location of model quotes in original source text.

A model quote is accepted when it identifies a passage of the cited text. The accepted
citation then carries that ORIGINAL passage, never the model's wording, so every later
check (whitespace-normalised containment) and the result view see document text only.

Levels, first match wins:

``exact``       the quote is a substring of the text;
``whitespace``  the same words with different whitespace;
``typography``  the same characters after normalising typography: quotation marks,
                dashes, soft hyphens, zero-width characters, Markdown and table markup,
                bullets, letter case, Unicode compatibility forms, line-break hyphenation
                and spaces between numbers and units;
``gaps``        pieces separated by an ellipsis, found in order within one text;
``anchor``      a paraphrase of one line or sentence of the cited text: every number
                of the quote occurs in it, its negations are the same, and it holds at
                least ANCHOR_WORD_SHARE of the quote's words. That line or sentence
                becomes the quote.

A quote whose numbers or negations are missing from the cited text is never accepted:
those are the statements a comparison depends on.
"""

from __future__ import annotations

import math
import re
import unicodedata
from array import array
from functools import lru_cache

ANCHOR_WORD_SHARE = 0.8

# Removed entirely: invisible characters, emphasis markup, quotation marks/apostrophes.
_REMOVED = frozenset(
    "\u00ad\u200b\u200c\u200d\u2060\ufeff*_`\"'\u201e\u201c\u201d\u201f\u201a\u2018\u2019\u201b\u00ab\u00bb\u2039\u203a\u00b4"
)
# Treated as whitespace: table pipes, heading marks and list bullets.
_SEPARATORS = frozenset("|#\u2022\u25aa\u25e6\u25cf\u25a0\u25a1\u25ba\u25b6\u2713\u2714\u00b7")
_DASHES = frozenset("\u2010\u2011\u2012\u2013\u2014\u2015\u2212\u2043")
_ELLIPSIS = re.compile(r"\s*(?:\[\s*\.{3,}\s*\]|\(\s*\.{3,}\s*\)|\.{3,})\s*")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_WORD = re.compile(r"[^\W\d_]{3,}")
_NEGATIONS = frozenset(
    {
        "nicht",
        "kein",
        "keine",
        "keinen",
        "keinem",
        "keiner",
        "keines",
        "ohne",
        "nie",
        "niemals",
        "weder",
        "not",
        "none",
        "never",
        "without",
        "neither",
        "nor",
    }
)
_SEGMENT_SPLIT = re.compile(r"(?<=[.!?;:])\s+(?=\S)")
_LONG_LINE = 300


# Whole offers are checked section by section; positions are stored compactly.
@lru_cache(maxsize=1024)
def canonical(text: str) -> tuple[str, array]:
    """Canonical form of `text` and, per canonical character, its original index."""
    chars: list[str] = []
    positions: list[int] = []

    def space(index):
        if chars and chars[-1] != " ":
            chars.append(" ")
            positions.append(index)

    for index, char in enumerate(text):
        if char.isspace() or char in _SEPARATORS:
            space(index)
            continue
        if char in _REMOVED:
            continue
        if char in _DASHES:
            char = "-"
        for part in unicodedata.normalize("NFKC", char).casefold():
            if part.isspace() or part in _SEPARATORS:
                space(index)
            elif part not in _REMOVED:
                chars.append(part)
                positions.append(index)
    while chars and chars[-1] == " ":
        chars.pop()
        positions.pop()
    # Same rules on both sides, so the forms stay comparable: join a word that a line
    # break hyphenated ("Anla- ge") and drop spaces between numbers and units ("400 V").
    joined_chars: list[str] = []
    joined_positions: list[int] = []
    count = len(chars)
    index = 0
    while index < count:
        char = chars[index]
        if (
            char == "-"
            and 0 < index
            and index + 2 < count
            and chars[index + 1] == " "
            and chars[index - 1].isalpha()
            and chars[index + 2].isalpha()
        ):
            index += 2
            continue
        if (
            char == " "
            and 0 < index < count - 1
            and (
                (chars[index - 1].isdigit() and not chars[index + 1].isspace())
                or (chars[index + 1].isdigit() and chars[index - 1].isalpha())
            )
            and not (chars[index - 1].isdigit() and chars[index + 1].isdigit())
        ):
            index += 1
            continue
        joined_chars.append(char)
        joined_positions.append(positions[index])
        index += 1
    return "".join(joined_chars), array("I", joined_positions)


def _original(text, positions, start, end):
    return text[positions[start] : positions[end - 1] + 1]


def _canonical_match(quote, text):
    query = canonical(quote)[0]
    if not query:
        return None
    form, positions = canonical(text)
    start = form.find(query)
    if start < 0:
        return None
    return _original(text, positions, start, start + len(query))


def _gap_match(quote, text):
    query = canonical(quote)[0]
    pieces = [p.strip() for p in _ELLIPSIS.split(query)]
    pieces = [p for p in pieces if p]
    if not pieces or pieces == [query] or sum(len(p) for p in pieces) < 8:
        return None
    form, positions = canonical(text)
    cursor, first = 0, None
    for piece in pieces:
        start = form.find(piece, cursor)
        if start < 0:
            return None
        first = start if first is None else first
        cursor = start + len(piece)
    return _original(text, positions, first, cursor)


def _digits(number):
    return re.sub(r"\D", "", number)


def _terms(form):
    words = set(_WORD.findall(form))
    return words - _NEGATIONS, set(_NUMBER.findall(form)), words & _NEGATIONS


def _covers(query, found):
    words, numbers, negations = query
    found_words, found_numbers, found_negations = found
    digits = {_digits(n) for n in found_numbers}
    return (
        all(n in found_numbers or _digits(n) in digits for n in numbers)
        and negations <= found_negations
        and len(words & found_words) >= math.ceil(ANCHOR_WORD_SHARE * len(words))
    )


def _segments(text):
    segments = []
    for line in re.finditer(r"[^\n]+", text):
        if len(line.group()) <= _LONG_LINE:
            segments.append((line.start(), line.end()))
            continue
        start = line.start()
        for split in _SEGMENT_SPLIT.finditer(line.group()):
            segments.append((start, line.start() + split.start()))
            start = line.start() + split.end()
        segments.append((start, line.end()))
    return [(s, e) for s, e in segments if text[s:e].strip()]


def anchor_match(quote, text):
    """The one line or sentence of `text` that the paraphrased `quote` describes.

    The passage is a single segment: numbers or negations from neighbouring sentences
    must never make a paraphrase look supported.
    """
    query = _terms(canonical(quote)[0])
    if len(query[0]) < 2:
        return None
    candidates = []
    for start, end in _segments(text):
        found = _terms(canonical(text[start:end])[0])
        # The passage must neither lack nor add a negation.
        if found[2] == query[2] and _covers(query, found):
            candidates.append((end - start, start, end))
    if not candidates:
        return None
    _, start, end = min(candidates)
    return text[start:end].strip()


def locate(quote: str, texts) -> tuple[str, str] | None:
    """(original passage, level) for a quote found literally or typographically."""
    if not quote.strip():
        return None
    texts = list(texts)
    for text in texts:
        if quote in text:
            return quote, "exact"
    pattern = r"\s+".join(re.escape(word) for word in quote.split())
    for text in texts:
        if match := re.search(pattern, text):
            return match.group(), "whitespace"
    for text in texts:
        if (found := _canonical_match(quote, text)) is not None:
            return found, "typography"
    for text in texts:
        if (found := _gap_match(quote, text)) is not None:
            return found, "gaps"
    return None


def anchor(quote: str, texts) -> str | None:
    for text in texts:
        if (found := anchor_match(quote, text)) is not None:
            return found
    return None
