"""Divide the recorded text of one PDF page into headings with text, lists and tables.

Word delivers such elements itself. Without them a whole page is one indivisible source
element, which mixes its topics and hides single requirements. Only positions are returned:
together the blocks always cover the complete original text.
"""

import re
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import Literal

# A long list is divided between its items, never inside one.
LIST_LIMIT = 1500

_HASHES = re.compile(r"\s{0,3}(#{1,6})\s")
_BOLD_LINE = re.compile(r"\s*\*\*[^*]{1,120}\*\*:?\s*$")
_BELOW_HASHES = 7
LIST_ITEM = re.compile(r"\s*(?:[-*•+–]|\d{1,3}[.)]|[a-zA-Z][.)])\s+\S")
_VISUAL = re.compile(
    r"visuell\w*\W+(?:\w+\W+)?beschreibung|bildbeschreibung|zeichnungsbeschreibung|visual description",
    re.IGNORECASE,
)
_HTML_TABLE = re.compile(r"<(/?)table\b", re.IGNORECASE)


@dataclass(frozen=True)
class PageBlock:
    start: int
    end: int
    kind: Literal["text", "table", "visual"] = "text"


def heading_level(line):
    """1 to 6 for Markdown headings, 7 for a line that is only bold, otherwise 0."""
    if match := _HASHES.match(line):
        return len(match.group(1))
    return _BELOW_HASHES if _BOLD_LINE.match(line) else 0


def _line_blocks(text):
    """Blocks by blank lines, headings and table borders; `kind` "heading" is internal."""
    blocks, position, start, kind = [], 0, 0, None
    html_depth, visual_level = 0, 0

    def close():
        nonlocal start, kind
        if kind:
            blocks.append((start, position, kind))
            start, kind = position, None

    for line in text.splitlines(keepends=True):
        tags = [-1 if closing else 1 for closing in _HTML_TABLE.findall(line)]
        heading = heading_level(line)
        if html_depth:
            html_depth = max(0, html_depth + sum(tags))
            position += len(line)
            if not html_depth:
                if visual_level:
                    continue
                close()
            continue
        if visual_level:
            # A description stays one block, so that no part loses its marking.
            if not heading or heading > visual_level:
                html_depth = max(0, sum(tags))
                position += len(line)
                continue
            visual_level = 0
            close()
        if not line.strip():
            position += len(line)
            close()
            continue
        table = bool(tags) or line.lstrip().startswith("|")
        if heading or (kind and table != (kind == "table")):
            close()
        if heading:
            visual_level = heading if _VISUAL.search(line) else 0
            kind = "visual" if visual_level else "heading"
        else:
            kind = kind if kind and kind != "heading" else "table" if table else "text"
        position += len(line)
        html_depth = max(0, sum(tags))
        if tags and not html_depth:
            close()
    close()
    return blocks


def _is_list(text):
    lines = [line for line in text.splitlines() if line.strip()]
    return bool(lines) and bool(LIST_ITEM.match(lines[0]))


def _joined(text, blocks):
    """A heading or an introduction belongs to what follows; loose list items to their list."""
    result, open_heading = [], False
    for start, end, kind in blocks:
        previous = result[-1] if result else None
        content = text[start:end]
        before = text[previous.start : previous.end].rstrip() if previous else ""
        joins = (
            previous is not None
            and kind != "visual"
            and previous.kind != "visual"
            and (
                open_heading
                or kind != "heading"
                and (
                    before.endswith((":", ":**", ":*"))
                    or previous.kind == kind == "text"
                    and _is_list(content)
                    and LIST_ITEM.match(before.splitlines()[-1])
                )
            )
        )
        shown = "text" if kind == "heading" else kind
        if joins:
            result[-1] = replace(
                previous, end=end, kind="table" if "table" in (shown, previous.kind) else "text"
            )
        else:
            result.append(PageBlock(start, end, shown))
        open_heading = kind == "heading"
    return result


def _divided(text, block):
    if block.kind != "text" or block.end - block.start <= LIST_LIMIT:
        return [block]
    lines, position = [], block.start
    for line in text[block.start : block.end].splitlines(keepends=True):
        if LIST_ITEM.match(line):
            lines.append((len(line) - len(line.lstrip()), position))
        position += len(line)
    outer = min((indent for indent, _ in lines), default=0)
    cuts, start, last = [], block.start, None
    for position in [p for indent, p in lines if indent == outer] + [block.end]:
        if last and position - start > LIST_LIMIT and last > start:
            cuts.append(last)
            start = last
        last = position
    edges = [block.start, *cuts, block.end]
    return [replace(block, start=a, end=b) for a, b in pairwise(edges)]


def page_blocks(text: str) -> list[PageBlock]:
    """Consecutive blocks from the first to the last character of the page."""
    blocks = _joined(text, _line_blocks(text))
    if not blocks:
        return [PageBlock(0, len(text))]
    blocks[0] = replace(blocks[0], start=0)
    blocks[-1] = replace(blocks[-1], end=len(text))
    return [part for block in blocks for part in _divided(text, block)]
