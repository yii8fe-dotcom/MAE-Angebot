"""Find places of the specification that no extracted requirement refers to.

Pure text comparison without a model. It lists statements that state an obligation or a
measured value; whether one of them really is a missing requirement is for a person to judge.
"""

import re
from bisect import bisect_left, bisect_right

from app.domain.page_blocks import LIST_ITEM, heading_level, page_blocks

_BINDING = re.compile(
    r"\b(?:muss|müssen|soll|sollen|sollte|sollten|darf|dürfen|mindestens|höchstens|maximal"
    r"|erforderlich|verbindlich|zwingend|verpflichtet|must|shall|should|required|mandatory)\b"
    r"|\b(?:ist|sind|hat|haben)\b.{0,160}?\b(?:zu\s+\w{2,}e?n|\w{2,}zu\w{2,}e?n)\b",
    re.IGNORECASE | re.DOTALL,
)
_MEASURE = re.compile(
    r"(?<![\w.,])[\d][\d.,]*\s*(?:[µm]?m[²³]?|[cdk]m[²³]?|[mk]?g|t|k?N|Nm|[km]?bar|[kM]?Pa|k?V|m?A|k?W|kVA"
    r"|[kMG]?Hz|°\s?C|K|%|ms|s|sec|Sek\.?|min|h|l|ml|dB(?:\(A\))?|m/s|Stück|Stk\.?|Teile|Zyklen"
    r"|Sekunden|Minuten|Stunden|Tage|Wochen|Monate|Jahre)(?!\w)"
)
_ABBREVIATION = re.compile(
    r"abb|abs|allg|bspw|bzgl|bzw|ca|d|d\.h|dgl|einschl|etc|evtl|exkl|gem|ggf|inkl|insb|kap|lt"
    r"|max|mind?|nr|o|o\.ä|s|sog|tab|u|u\.a|usw|vgl|z|z\.b|zzgl"
)
_WORD = re.compile(r"[^\W\d_]{4,}")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_TABLE_RULE = re.compile(r"[\s|:+-]+")
_CELL_END = re.compile(r"</t[dh]>\s*(?=<t[dh])", re.IGNORECASE)
_SAME_WORDS = 0.8


def _sentences(text, start, end):
    tokens = [(m.start(), m.end()) for m in re.compile(r"\S+").finditer(text, start, end)]
    first = None
    for index, (left, right) in enumerate(tokens):
        first = left if first is None else first
        token = text[left:right].rstrip('*_)"“”')
        following = text[tokens[index + 1][0]] if index + 1 < len(tokens) else ""
        ends = (
            token.endswith((".", "!", "?"))
            and not _ABBREVIATION.fullmatch(token.lstrip("(").lower().rstrip("."))
            and not re.fullmatch(r"(?:\d{1,3}|[A-Za-z])\.", token)
            and not following.islower()
        )
        if ends or not following:
            yield first, right
            first = None


def _text_statements(text, block):
    """List items, clauses and sentences; a line break inside a sentence does not end it."""
    position = start = block.start
    for line in text[block.start : block.end].splitlines(keepends=True):
        heading = heading_level(line)
        if heading or LIST_ITEM.match(line) or not line.strip():
            yield from _sentences(text, start, position)
            start = position + (len(line) if heading else 0)
        position += len(line)
    yield from _sentences(text, start, block.end)


def _table_statements(text, block):
    content = text[block.start : block.end]
    rows = [
        (m.start(), m.end())
        for m in re.finditer(r"<tr\b.*?(?:</tr>|\Z)", content, re.IGNORECASE | re.DOTALL)
    ]
    position = 0
    for line in content.splitlines(keepends=True):
        if not any(a < position + len(line) and position < b for a, b in rows):
            rows.append((position, position + len(line)))
        position += len(line)
    for start, end in sorted(rows):
        if not _TABLE_RULE.fullmatch(content[start:end]):
            yield block.start + start, block.start + end


def _statements(text):
    for block in page_blocks(text):
        if block.kind == "table":
            yield from ((a, b, "table") for a, b in _table_statements(text, block))
        else:
            yield from ((a, b, block.kind) for a, b in _text_statements(text, block))


def _shown(text):
    text = re.sub(r"<[^>]+>", " ", _CELL_END.sub(" | ", text))
    text = re.sub(r"\*\*|__", "", text)
    text = " ".join(text.split()).strip("| ")
    return re.sub(r"^(?:[-*•+–])\s+", "", text)


def _reason(statement, kind):
    if not _WORD.search(statement) or re.search(r"\.{4,}", statement):
        return None  # A bare value, or a line of the table of contents.
    if _BINDING.search(statement):
        return "binding"
    # Every dimension in a drawing has a unit; alone it is no statement.
    return "measure" if kind != "visual" and _MEASURE.search(statement) else None


def _quoted_intervals(text, quotes):
    """Original positions of all quotes, independent of line breaks and spaces."""
    tokens = [(m.start(), m.end()) for m in re.finditer(r"\S+", text)]
    starts, cursor = [], 0
    for left, right in tokens:
        starts.append(cursor)
        cursor += right - left + 1
    plain = " ".join(text[left:right] for left, right in tokens)
    intervals = []
    for quote in quotes:
        quote = " ".join(quote.split())
        found = plain.find(quote) if quote else -1
        while found >= 0:
            first = bisect_right(starts, found) - 1
            last = bisect_left(starts, found + len(quote)) - 1
            intervals.append((tokens[first][0], tokens[last][1]))
            found = plain.find(quote, found + len(quote))
    return intervals


def _content(text):
    words = {w.casefold() for w in _WORD.findall(text) if not _BINDING.fullmatch(w)}
    return words, set(_NUMBER.findall(text))


def uncovered_statements(documents, requirements):
    """{"available", "checked", "places"}: statements in document order, each text once."""
    references = [d for d in documents if d.active and d.kind == "reference"]
    quotes, contents = {}, {}
    for requirement in requirements:
        content = _content(f"{requirement.title} {requirement.text} {requirement.conditions}")
        for evidence in requirement.evidence:
            key = (evidence.document_id, evidence.section_id)
            quotes.setdefault(key, set()).add(evidence.quote)
            contents.setdefault(evidence.document_id, {})[requirement.id] = content
    if not any(d.id in contents for d in references):
        return {"available": False, "checked": 0, "places": []}

    checked, covered, places = 0, set(), {}
    for document in references:
        for section in document.sections:
            intervals = _quoted_intervals(section.text, quotes.get((document.id, section.id), ()))
            for start, end, kind in _statements(section.text):
                shown = _shown(section.text[start:end])
                reason = _reason(shown, kind)
                if not reason:
                    continue
                checked += 1
                words, numbers = _content(shown)
                if any(a < end and start < b for a, b in intervals) or any(
                    words
                    and numbers <= found_numbers
                    and len(words & found_words) >= _SAME_WORDS * len(words)
                    for found_words, found_numbers in contents.get(document.id, {}).values()
                ):
                    covered.add(shown)
                    continue
                places.setdefault(
                    shown,
                    {
                        "document_id": document.id,
                        "document_name": document.name,
                        "section_id": section.id,
                        "label": section.label,
                        "text": shown,
                        "reason": reason,
                    },
                )
    return {
        "available": True,
        "checked": checked,
        "places": [place for text, place in places.items() if text not in covered],
    }
