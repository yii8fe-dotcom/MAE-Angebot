"""Word structure as stored in a project: blocks, inline formats and their style catalogs.

The Word importer (adapters/outbound/documents/word_reader) writes these blocks once;
everything here reads them back without opening the original file.
"""

# v4 binds run formatting to exact source spans and retains referenced list/style dependencies.
WORD_IMPORT_VERSION = "word-ooxml-v4"
_FORMAT_IDS = {"styles": "style_ids", "numbering": "numbering_ids"}
_STYLE_TAGS = {"pStyle", "rStyle", "tblStyle", "link", "next", "styleLink", "numStyleLink"}


def format_references(value):
    """Explicit OOXML references. basedOn chains and abstractNum are stored inline."""
    if isinstance(value, dict):
        tag = value.get("tag")
        if tag in _STYLE_TAGS or tag == "numId":
            identifier = value.get("attributes", {}).get("val")
            if identifier is not None:
                yield ("numbering" if tag == "numId" else "styles"), identifier
        for child in value.values():
            yield from format_references(child)
    elif isinstance(value, list):
        for child in value:
            yield from format_references(child)


def resolve_formats(catalogs, references):
    """Follow cross-references from visible styles and lists, including cyclic links."""
    selected = {}
    pending = set(references)
    while pending:
        catalog, identifier = pending.pop()
        if identifier in selected.get(catalog, {}) or identifier not in catalogs.get(catalog, {}):
            continue
        definition = catalogs[catalog][identifier]
        selected.setdefault(catalog, {})[identifier] = definition
        pending.update(format_references(definition))
    return {
        catalog: {i: entries[i] for i in sorted(entries)}
        for catalog, entries in sorted(selected.items())
    }


def format_fields(catalogs, blocks):
    if not catalogs:
        return {}
    references = (
        (catalog, identifier)
        for block in blocks
        for catalog, field in _FORMAT_IDS.items()
        for identifier in block.get(field, ())
    )
    selected = resolve_formats(catalogs, references)
    return {"format_definitions": selected} if selected else {}


def word_blocks(fragment):
    provenance = fragment.provenance
    if provenance.get("reader_metadata", {}).get("importer_version") == WORD_IMPORT_VERSION:
        return provenance.get("blocks", ())
    return ()


def word_blocks_for_span(blocks, start, end, *, last):
    """Keep intersecting inline formats and the properties that apply to the whole paragraph."""

    def visible(item):
        if "end" not in item:
            return True
        first, stop = item["offset"], item["end"]
        if first == stop:
            return start <= first < end or last and first == end
        return first < end and start < stop

    result = []
    for block in blocks:
        formatting = block.get("formatting", [])
        kept = [item for item in formatting if visible(item)]
        if len(kept) != len(formatting):
            block = {**block, "formatting": kept}
            direct = set(format_references(block))
            for catalog, field in _FORMAT_IDS.items():
                ids = [i for i in block.pop(field, ()) if (catalog, i) in direct]
                if ids:
                    block[field] = ids
        result.append(block)
    return result
