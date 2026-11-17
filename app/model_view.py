"""Compact, model-facing views of source elements.

Stored documents keep their complete original formatting, table topology and reader
metadata for provenance. Model prompts only need the original text plus the layout
signals that carry meaning: heading level, list level and number, table position and
the matching first-row/first-column cells. Raw OOXML formatting trees, run fonts,
style chains and table grids made model inputs roughly 100 times larger than the text.
"""

import re

MODEL_VIEW_VERSION = "compact-layout-v1"

# Section/fragment fields that help interpret a source element. Everything else
# (raw blocks, reader metadata, hashes, XML paths, coordinates) stays stored only.
_SECTION_FIELDS = ("page_number", "heading_path", "parent_id", "related_ids", "source_part")
_FRAGMENT_PROVENANCE = (
    "page_number",
    "heading_path",
    "kind",
    "parent_id",
    "related_ids",
    "source_part",
    "table_context",
    "layout",
)
_MAIN_PART = "word/document.xml"
_HEADING_NAME = re.compile(r"(?:heading|überschrift|berschrift)\s*(\d)", re.IGNORECASE)
_CELL_HINT_CHARS = 120


def _nodes(tree):
    """Pre-order walk over the reader's {"tag", "attributes", "children"} trees."""
    if isinstance(tree, list):
        for item in tree:
            yield from _nodes(item)
    elif isinstance(tree, dict):
        if "tag" in tree:
            yield tree
        yield from _nodes(tree.get("children", []))


def _first(tree, tag):
    return next((node for node in _nodes(tree) if node.get("tag") == tag), None)


def _val(node, key="val"):
    return (node or {}).get("attributes", {}).get(key)


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _letters(number, upper):
    text = ""
    while number > 0:
        number, rest = divmod(number - 1, 26)
        text = chr(ord("a") + rest) + text
    return text.upper() if upper else text


def _roman(number, upper):
    values = (
        (1000, "m"),
        (900, "cm"),
        (500, "d"),
        (400, "cd"),
        (100, "c"),
        (90, "xc"),
        (50, "l"),
        (40, "xl"),
        (10, "x"),
        (9, "ix"),
        (5, "v"),
        (4, "iv"),
        (1, "i"),
    )
    text = ""
    for value, symbol in values:
        while number >= value:
            text, number = text + symbol, number - value
    return text.upper() if upper else text


def _format_number(number, number_format):
    if number_format in ("decimal", "decimalZero"):
        return str(number).zfill(2) if number_format == "decimalZero" else str(number)
    if number_format in ("lowerLetter", "upperLetter"):
        return _letters(number, number_format == "upperLetter")
    if number_format in ("lowerRoman", "upperRoman"):
        return _roman(number, number_format == "upperRoman")
    return None


class _Numbering:
    """Recompute visible Word list labels such as "3.2.1", absent from the run text."""

    def __init__(self, definitions):
        self.definitions = definitions or {}
        self.counters = {}

    def level(self, num_id, ilvl):
        entry = self.definitions.get(num_id) or {}
        abstract = entry.get("abstract") or {}
        return abstract, next(
            (
                node
                for node in abstract.get("children", [])
                if node.get("tag") == "lvl" and _int(_val(node, "ilvl")) == ilvl
            ),
            None,
        )

    def label(self, num_id, ilvl):
        abstract, level = self.level(num_id, ilvl)
        if level is None:
            return None, None
        number_format = _val(_first(level.get("children", []), "numFmt")) or "decimal"
        pattern = _val(_first(level.get("children", []), "lvlText"))
        # Word continues counters per abstract definition across numIds that share it.
        key = _val(abstract, "abstractNumId") or num_id
        counters = self.counters.setdefault(key, {})
        start = _int(_val(_first(level.get("children", []), "start"))) or 1
        counters[ilvl] = counters.get(ilvl, start - 1) + 1
        for deeper in [lvl for lvl in counters if lvl > ilvl]:
            del counters[deeper]
        if number_format == "bullet":
            return number_format, "•"
        if pattern is None or number_format == "none":
            return number_format, None
        rendered = pattern
        for index in range(9, 0, -1):
            token = f"%{index}"
            if token not in rendered:
                continue
            _, parent = self.level(num_id, index - 1)
            parent_format = (
                _val(_first(parent.get("children", []), "numFmt")) if parent else None
            ) or "decimal"
            parent_start = (
                _int(_val(_first(parent.get("children", []), "start"))) if parent else None
            ) or 1
            value = _format_number(counters.get(index - 1, parent_start), parent_format)
            if value is None:
                return number_format, None
            rendered = rendered.replace(token, value)
        return number_format, rendered


def _paragraph_hints(block, metadata, numbering):
    hints = {}
    formatting = block.get("formatting") or []
    style_id = _val(_first(formatting, "pStyle"))
    chain = ((metadata.get("styles") or {}).get(style_id) or []) if style_id else []
    style_name = _val(_first(chain[0], "name")) if chain else None
    if style_id:
        hints["style"] = style_name or style_id
    outline = _int(_val(_first(formatting, "outlineLvl")))
    if outline is None:
        outline = next(
            (
                value
                for style in chain
                if (value := _int(_val(_first(style, "outlineLvl")))) is not None
            ),
            None,
        )
    if outline is not None and 0 <= outline < 9:
        hints["heading_level"] = outline + 1
    elif match := _HEADING_NAME.search(f"{style_name or ''} {style_id or ''}"):
        hints["heading_level"] = int(match.group(1))
    num_pr = _first(formatting, "numPr") or next(
        (node for style in chain if (node := _first(style, "numPr")) is not None), None
    )
    num_id = _val(_first(num_pr, "numId")) if num_pr else None
    if num_id and num_id != "0":
        ilvl = _int(_val(_first(num_pr, "ilvl"))) or 0
        number_format, label = numbering.label(num_id, ilvl)
        hints["list"] = {
            "level": ilvl + 1,
            **({"format": number_format} if number_format else {}),
            **({"label": label} if label else {}),
        }
    return hints


def _short(text):
    text = " ".join(text.split())
    return text if len(text) <= _CELL_HINT_CHARS else text[: _CELL_HINT_CHARS - 1] + "…"


def layout_hints(document):
    """Per-section meaningful layout signals, computed once in document order."""
    metadata = getattr(document, "structure_metadata", None) or {}
    numbering = _Numbering(metadata.get("numbering"))
    hints = {}
    cell_text = {}
    for section in document.sections:
        current = {}
        for block in section.blocks or []:
            if block.get("type") == "table":
                columns = len(block.get("grid") or []) or max(
                    (len(row.get("cells", [])) for row in block.get("rows", [])), default=0
                )
                current["table"] = {"rows": len(block.get("rows", [])), "columns": columns}
                continue
            if block.get("type") == "paragraph":
                current.update(_paragraph_hints(block, metadata, numbering))
            if block.get("table_id") is not None and "row" in block and "column" in block:
                cell = {"row": block["row"] + 1, "column": block["column"] + 1}
                if (block.get("grid_span") or 1) > 1:
                    cell["column_span"] = block["grid_span"]
                if block.get("v_merge"):
                    cell["vertical_merge"] = block["v_merge"]
                current["table_cell"] = cell
                key = (block["table_id"], block["row"], block["column"])
                cell_text[key] = (cell_text.get(key, "") + " " + section.text).strip()
        if current:
            hints[section.id] = current
    # Repeat the first-row and first-column texts of each cell's table: a value such
    # as "75" is otherwise only interpretable by locating distant header cells.
    for section in document.sections:
        cell = hints.get(section.id, {}).get("table_cell")
        block = next((b for b in section.blocks or [] if b.get("table_id") is not None), None)
        if not cell or block is None:
            continue
        table, row, column = block["table_id"], block["row"], block["column"]
        if row > 0 and (header := cell_text.get((table, 0, column))):
            cell["first_row_text"] = _short(header)
        if column > 0 and (label := cell_text.get((table, row, 0))):
            cell["first_column_text"] = _short(label)
    return hints


def _present(value):
    return value not in (None, "", [], {})


def compact_fragment(fragment):
    """A valid SourceFragment dict whose provenance keeps only interpretive signals."""
    data = fragment.model_dump()
    original = data.pop("provenance", None) or {}
    provenance = {key: original[key] for key in _FRAGMENT_PROVENANCE if _present(original.get(key))}
    if provenance.get("source_part") == _MAIN_PART:
        del provenance["source_part"]
    data["provenance"] = provenance
    return data


def compact_section(section, hints=None):
    """Original section text and identity for citations, without raw formatting data."""
    data = {"id": section.id, "label": section.label, "kind": section.kind, "text": section.text}
    for key in _SECTION_FIELDS:
        value = getattr(section, key, None)
        if _present(value) and not (key == "source_part" and value == _MAIN_PART):
            data[key] = value
    if hints:
        data["layout"] = hints
    return data


# Offer documents travel in full with every comparison call. Their sections use short
# per-document aliases (e1, e2, ...) instead of 26-character source IDs, and leave out
# labels, default kinds, structural links and empty paragraphs. The application maps
# cited aliases back to the source IDs before any citation is validated or stored.
ALIAS_PREFIX = "e"
SECTION_ID_NOTE = (
    "Section ids such as e12 are short identifiers valid for this request; cite them "
    "unchanged as section_id together with the document_id."
)
_KEPT_EMPTY = {"table", "image"}


def section_aliases(document):
    return {s.id: f"{ALIAS_PREFIX}{n}" for n, s in enumerate(document.sections, 1)}


def offer_layout(hints):
    """Compact layout cues for offers: what helps reading, without raw names or nesting."""
    if not hints:
        return {}
    layout = {}
    if hints.get("heading_level"):
        layout["heading"] = hints["heading_level"]
    if hints.get("list"):
        item = hints["list"]
        layout["list"] = item.get("label") or f"level {item.get('level', 1)}"
    if hints.get("table"):
        layout["table"] = f"{hints['table']['rows']}x{hints['table']['columns']}"
    cell = hints.get("table_cell")
    if cell:
        layout["cell"] = f"r{cell['row']}c{cell['column']}"
        if cell.get("column_span"):
            layout["span"] = cell["column_span"]
        if cell.get("first_row_text"):
            layout["column_header"] = cell["first_row_text"]
        if cell.get("first_column_text"):
            layout["row_label"] = cell["first_column_text"]
    return layout


def offer_section(section, alias, hints=None):
    """The model-facing form of one offer section, or None for empty filler."""
    if not section.text.strip() and section.kind not in _KEPT_EMPTY:
        return None
    data = {"id": alias, "text": section.text}
    # A cell is recognisable by its "cell" position; paragraphs are the default kind.
    if section.kind not in ("paragraph", "table_cell"):
        data["kind"] = section.kind
    for key in ("page_number", "heading_path"):
        value = getattr(section, key, None)
        if _present(value):
            data[key] = value
    if section.source_part and section.source_part != _MAIN_PART:
        data["source_part"] = section.source_part
    data.update(offer_layout(hints))
    return data


def alias_resolver(documents):
    """(document_id, alias) -> source section ID for the given documents."""
    return {
        (document.id, alias): identifier
        for document in documents
        for identifier, alias in section_aliases(document).items()
        if alias != identifier
    }


def resolve_citations(citations, resolver):
    """Replace cited aliases by source IDs in place; other IDs stay unchanged."""
    for citation in citations or []:
        if isinstance(citation, dict):
            key = (citation.get("document_id"), citation.get("section_id"))
            if key in resolver:
                citation["section_id"] = resolver[key]
        else:
            key = (citation.document_id, citation.section_id)
            if key in resolver:
                citation.section_id = resolver[key]
