"""OOXML source inventory. Technical boundaries only; semantics belong to the model.

No Office renderer and no heading/TOC heuristics. XML paths and byte hashes bind IDs
to an immutable original. Tables retain their grid, cell spans and paragraph order.
"""

import hashlib
import io
import posixpath
import zipfile
import zlib
from xml.etree import ElementTree as ET

from app.domain.models import DocumentImage, Section

# v4 binds run formatting to exact source spans and retains referenced list/style dependencies.
WORD_IMPORT_VERSION = "word-ooxml-v4"
WORD_NAMESPACES = {
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
}


def local(tag):
    return tag.rsplit("}", 1)[-1]


def attrs(node):
    return {local(k): v for k, v in node.attrib.items()}


def properties(node):
    """Retain formatting data, without interpreting it as a semantic assertion."""
    result = {"tag": local(node.tag)}
    if node.attrib:
        result["attributes"] = attrs(node)
    if len(node):
        result["children"] = [properties(c) for c in node]
    return result


_FORMAT_IDS = {"styles": "style_ids", "numbering": "numbering_ids"}
_STYLE_TAGS = {"pStyle", "rStyle", "tblStyle", "link", "next", "styleLink", "numStyleLink"}


def _format_references(value):
    """Explicit OOXML references. basedOn chains and abstractNum are stored inline."""
    if isinstance(value, dict):
        tag = value.get("tag")
        if tag in _STYLE_TAGS or tag == "numId":
            identifier = value.get("attributes", {}).get("val")
            if identifier is not None:
                yield ("numbering" if tag == "numId" else "styles"), identifier
        for child in value.values():
            yield from _format_references(child)
    elif isinstance(value, list):
        for child in value:
            yield from _format_references(child)


def _resolve_formats(catalogs, references):
    """Follow cross-references from visible styles and lists, including cyclic links."""
    selected = {}
    pending = set(references)
    while pending:
        catalog, identifier = pending.pop()
        if identifier in selected.get(catalog, {}) or identifier not in catalogs.get(catalog, {}):
            continue
        definition = catalogs[catalog][identifier]
        selected.setdefault(catalog, {})[identifier] = definition
        pending.update(_format_references(definition))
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
    selected = _resolve_formats(catalogs, references)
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
            direct = set(_format_references(block))
            for catalog, field in _FORMAT_IDS.items():
                ids = [i for i in block.pop(field, ()) if (catalog, i) in direct]
                if ids:
                    block[field] = ids
        result.append(block)
    return result


def _symbol_font():
    table = {}
    for start, characters in (
        (0x20, " !∀#∃%&∋()∗+,−./0123456789:;<=>?≅"),
        (0x41, "ΑΒΧΔΕΦΓΗΙϑΚΛΜΝΟΠΘΡΣΤΥςΩΞΨΖ[∴]⊥_"),
        (0x61, "αβχδεφγηιϕκλμνοπθρστυϖωξψζ{|}∼"),
        (0xA0, "€ϒ′≤⁄∞ƒ♣♦♥♠↔←↑→↓°±″≥×∝∂•÷≠≡≈…"),
        (0xC0, "ℵℑℜ℘⊗⊕∅∩∪⊃⊇⊄⊂⊆∈∉∠∇®©™∏√⋅¬∧∨⇔⇐⇑⇒⇓◊〈®©™∑"),
    ):
        table.update({start + offset: char for offset, char in enumerate(characters)})
    table.update({0xBF: "↵", 0xF1: "〉", 0xF2: "∫"})
    return table


# Word stores symbol-font glyphs as w:sym codes (often F0xx). Unmapped codes stay
# explicitly unprocessed instead of being guessed.
SYMBOL_FONTS = {
    "symbol": _symbol_font(),
    "wingdings": {
        0x4A: "☺",
        0x4C: "☹",
        0x6C: "●",
        0x6E: "■",
        0x6F: "□",
        0x71: "❑",
        0x72: "❒",
        0x75: "◆",
        0x76: "❖",
        0x77: "⬥",
        0x78: "⌧",
        0xA1: "○",
        0xA7: "▪",
        0xA8: "☐",
        0xD8: "➢",
        0xF0: "⇨",
        0xFB: "✗",
        0xFC: "✓",
        0xFD: "☒",
        0xFE: "☑",
    },
    "wingdings2": {0x4F: "✗", 0x50: "✓", 0x52: "☑", 0x54: "☒", 0xA3: "☐"},
}


def symbol_text(raw):
    font = "".join(raw.get("font", "").split()).lower()
    try:
        code = int(raw.get("char", ""), 16)
    except ValueError:
        return ""
    table = SYMBOL_FONTS.get(font)
    if 0xF000 <= code <= 0xF0FF:
        code -= 0xF000
        if table is None:
            return ""
    if table is not None:
        return table.get(code, "")
    if code < 0x20 or 0xD800 <= code <= 0xDFFF or code > 0x10FFFF:
        return ""
    return chr(code)


def _on(node):
    return node is not None and attrs(node).get("val", "true").lower() not in {"0", "false", "off"}


def form_field_text(field_char):
    """Visible value of a legacy checkbox or dropdown form field (FORMCHECKBOX/FORMDROPDOWN)."""
    data = next((c for c in field_char if local(c.tag) == "ffData"), None)
    if data is None:
        return ""
    checkbox = next((c for c in data if local(c.tag) == "checkBox"), None)
    if checkbox is not None:
        checked = next((c for c in checkbox if local(c.tag) == "checked"), None)
        if checked is None:
            checked = next((c for c in checkbox if local(c.tag) == "default"), None)
        return "☒" if _on(checked) else "☐"
    dropdown = next((c for c in data if local(c.tag) == "ddList"), None)
    if dropdown is not None:
        entries = [attrs(c).get("val", "") for c in dropdown if local(c.tag) == "listEntry"]
        chosen = next((c for c in dropdown if local(c.tag) == "result"), None)
        if chosen is None:
            chosen = next((c for c in dropdown if local(c.tag) == "default"), None)
        index = attrs(chosen).get("val", "0") if chosen is not None else "0"
        if index.isdigit() and int(index) < len(entries):
            return entries[int(index)]
    return ""


_MATH_PASSTHROUGH = {
    "oMath",
    "r",
    "e",
    "num",
    "den",
    "sub",
    "sup",
    "deg",
    "fName",
    "lim",
    "box",
    "ins",
    "moveTo",
    "smartTag",
    "customXml",
    "sdt",
    "sdtContent",
    "hyperlink",
}
_MATH_IGNORED = {
    "del",
    "moveFrom",
    "bookmarkStart",
    "bookmarkEnd",
    "proofErr",
    "commentRangeStart",
    "commentRangeEnd",
    "permStart",
    "permEnd",
    "lastRenderedPageBreak",
}


def omml_text(node):
    """Readable linear text of an OMML formula plus the structures it cannot express.

    Concatenating the text nodes would turn the fraction 1/2 into "12". Unknown
    structures keep their text but are returned, so the caller records them.
    """
    unknown = set()

    def child(parent, name):
        return (
            next((c for c in parent if local(c.tag) == name), None) if parent is not None else None
        )

    def prop(parent, properties, name, default):
        element = child(child(parent, properties), name)
        return default if element is None else attrs(element).get("val", default)

    def arg(parent, name):
        element = child(parent, name)
        return render(element) if element is not None else ""

    def all_of(parent, name):
        return [render(c) for c in parent if local(c.tag) == name]

    def render(current):
        tag = local(current.tag)
        if tag in _MATH_IGNORED or tag.endswith("Pr"):
            return ""
        if tag == "t":
            return current.text or ""
        if tag == "tab":
            return "\t"
        if tag in {"br", "cr"}:
            return "\n"
        if tag == "sym":
            symbol = symbol_text(attrs(current))
            if not symbol:
                unknown.add("sym")
            return symbol
        if tag == "oMathPara":
            return "\n".join(all_of(current, "oMath"))
        if tag == "f":
            if prop(current, "fPr", "type", "bar") == "noBar":
                unknown.add("f:noBar")
            return f"({arg(current, 'num')})/({arg(current, 'den')})"
        if tag == "sSup":
            return f"{arg(current, 'e')}^({arg(current, 'sup')})"
        if tag == "sSub":
            return f"{arg(current, 'e')}_({arg(current, 'sub')})"
        if tag == "sSubSup":
            return f"{arg(current, 'e')}_({arg(current, 'sub')})^({arg(current, 'sup')})"
        if tag == "sPre":
            return f"_({arg(current, 'sub')})^({arg(current, 'sup')}){arg(current, 'e')}"
        if tag == "rad":
            degree = arg(current, "deg")
            return (f"({degree})" if degree.strip() else "") + f"√({arg(current, 'e')})"
        if tag == "d":
            begin = prop(current, "dPr", "begChr", "(")
            end = prop(current, "dPr", "endChr", ")")
            separator = prop(current, "dPr", "sepChr", "|")
            return begin + separator.join(all_of(current, "e")) + end
        if tag == "nary":
            sub, sup = arg(current, "sub"), arg(current, "sup")
            return (
                prop(current, "naryPr", "chr", "∫")
                + (f"_({sub})" if sub.strip() else "")
                + (f"^({sup})" if sup.strip() else "")
                + f"({arg(current, 'e')})"
            )
        if tag == "func":
            body = arg(current, "e")
            return arg(current, "fName") + (body if body[:1] in "([{" and body else f"({body})")
        if tag == "limLow":
            return f"{arg(current, 'e')}_({arg(current, 'lim')})"
        if tag == "limUpp":
            return f"{arg(current, 'e')}^({arg(current, 'lim')})"
        if tag == "eqArr":
            return "; ".join(all_of(current, "e"))
        if tag == "m":
            rows = [", ".join(all_of(row, "e")) for row in current if local(row.tag) == "mr"]
            return "[" + "; ".join(rows) + "]"
        if tag not in _MATH_PASSTHROUGH:
            unknown.add(tag)
        return "".join(render(c) for c in current)

    return render(node), sorted(unknown)


def structural_children(node, wanted):
    """OOXML content-control/revision wrappers do not remove rows or cells."""
    for child in node:
        tag = local(child.tag)
        if tag == wanted:
            yield child
        elif tag in {"sdt", "sdtContent", "customXml", "ins", "moveTo"}:
            yield from structural_children(child, wanted)


def open_word(data):
    archive = zipfile.ZipFile(io.BytesIO(data))
    if (
        len(archive.infolist()) > 2000
        or sum(i.file_size for i in archive.infolist()) > 50 * 1024 * 1024
    ):
        archive.close()
        raise ValueError("Die entpackte Word-Datei ist zu groß (max. 50 MB).")
    return archive


def read_word(data):
    try:
        with open_word(data) as archive:
            return _Inventory(archive, hashlib.sha256(data).hexdigest()).read()
    except (
        zipfile.BadZipFile,
        zlib.error,
        KeyError,
        ET.ParseError,
        RuntimeError,
        NotImplementedError,
    ) as error:
        raise ValueError(
            "Die DOCX-Datei konnte nicht gelesen werden. Bitte eine gültige, unverschlüsselte Word-Datei verwenden."
        ) from error


class _Inventory:
    def __init__(self, archive, digest):
        self.archive, self.digest = archive, digest
        self.sections, self.images, self.unprocessed = [], [], []
        self.paths, self.relations, self.read_parts = {}, {}, set()
        self.styles, self.numbering = {}, {}
        self.pending = []

    def identifier(self, part, path):
        return (
            "w-"
            + hashlib.sha256(
                f"{WORD_IMPORT_VERSION}:{self.digest}:{part}:{path}".encode()
            ).hexdigest()[:24]
        )

    def xml(self, part):
        root = ET.fromstring(self.archive.read(part))

        def index(node, path):
            self.paths[id(node)] = path
            counts = {}
            for child in node:
                tag = local(child.tag)
                counts[tag] = counts.get(tag, 0) + 1
                index(child, f"{path}/{tag}[{counts[tag]}]")

        index(root, "/" + local(root.tag))
        return root

    def rels(self, part):
        if part in self.relations:
            return self.relations[part]
        path = posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")
        result = {}
        if path in self.archive.namelist():
            for node in ET.fromstring(self.archive.read(path)):
                raw = node.attrib
                external = raw.get("TargetMode") == "External"
                target = raw.get("Target", "")
                if not external:
                    target = (
                        target.lstrip("/")
                        if target.startswith("/")
                        else posixpath.normpath(posixpath.join(posixpath.dirname(part), target))
                    )
                result[raw.get("Id")] = {
                    "target": target,
                    "external": external,
                    "type": raw.get("Type", ""),
                }
        self.relations[part] = result
        return result

    def section(
        self, part, node, text="", kind="text", parent=None, blocks=None, suffix="", metadata=None
    ):
        path = self.paths[id(node)] + suffix
        labels = {
            "paragraph": "Absatz",
            "table": "Tabelle",
            "table_cell": "Tabelleninhalt",
            "image": "Bild",
            "text_box": "Textfeld",
            "unsupported": "Unerfasstes Objekt",
            "section_properties": "Abschnittsformat",
            "hdr": "Kopfzeile",
            "ftr": "Fußzeile",
            "footnote": "Fußnote",
            "endnote": "Endnote",
        }
        section = Section(
            id=self.identifier(part, path),
            label=f"{labels.get(kind, kind)} {len(self.sections) + 1}",
            text=text,
            source_part=part,
            source_path=path,
            parent_id=parent,
            kind=kind,
            blocks=blocks or [],
            reader_metadata={
                "importer_version": WORD_IMPORT_VERSION,
                "document_sha256": self.digest,
                **(metadata or {}),
            },
        )
        self.sections.append(section)
        return section

    def unsupported(self, part, node, reason, parent=None):
        section = self.section(part, node, kind="unsupported", parent=parent)
        self.unprocessed.append(
            {
                "element_id": section.id,
                "source_part": part,
                "source_path": section.source_path,
                "reason": reason,
            }
        )

    def image(self, part, node, parent, offset):
        section = self.section(
            part, node, kind="image", parent=parent, metadata={"inline_offset": offset}
        )
        raw = attrs(node)
        rid = raw.get("embed") or raw.get("link") or raw.get("id", "")
        relation = self.rels(part).get(rid, {})
        target = relation.get("target", "")
        reason, digest = "", ""
        if relation.get("external"):
            reason = "Extern verknüpftes Bild nicht abgerufen."
        elif not target or target not in self.archive.namelist() or target.startswith("../"):
            reason = "Bildbeziehung oder eingebettete Bilddatei fehlt."
        else:
            binary = self.archive.read(target)
            digest = hashlib.sha256(binary).hexdigest()
            try:
                from PIL import Image

                with Image.open(io.BytesIO(binary)) as image:
                    if (
                        image.width * image.height > 32_000_000
                        or getattr(image, "n_frames", 1) != 1
                    ):
                        reason = "Bild zu groß oder mehrteilig; keine automatische Kürzung."
                    else:
                        image.verify()
            except Exception:  # noqa: BLE001 — a malformed optional image remains explicitly unprocessed
                reason = "Bildformat ohne vorhandenen Renderer nicht darstellbar."
        entry = DocumentImage(
            id=section.id,
            section_id=section.id,
            source_part=part,
            relationship_id=rid,
            asset_part=target,
            sha256=digest,
            status="unsupported" if reason else "pending",
            reason=reason,
        )
        self.images.append(entry)
        section.blocks = [
            {
                "type": "image_reference",
                "image_id": entry.id,
                "relationship_id": rid,
                "asset_part": target,
                "sha256": digest,
            }
        ]

    def paragraph(self, part, node, parent=None, context=None):
        # The full paragraph remains byte-for-byte character faithful. Anchors carry
        # character offsets, so inline images/text boxes can be located within it.
        text, anchors, formatting, fields = io.StringIO(), [], [], []
        open_fields = []  # [visible legacy form value, has its own result runs]
        math_gaps = {}

        def inline(current):
            tag = local(current.tag)
            if tag in {"del", "moveFrom"}:
                return
            if tag == "r":
                first = len(formatting)
                for child in current:
                    inline(child)
                for item in formatting[first:]:
                    if item["tag"] == "rPr":
                        item["end"] = text.tell()
                return
            if tag in {"oMath", "oMathPara"}:
                rendered, unknown = omml_text(current)
                offset = text.tell()
                fields.append({"offset": offset, "tag": tag, "length": len(rendered)})
                # Linearized math is one source interval. Its native run styles
                # still belong to the equation even though inline() skips its children.
                refs = [
                    properties(c)
                    for c in current.iter()
                    if local(c.tag) in {"rStyle", "pStyle", "numId"}
                ]
                if refs:
                    formatting.append(
                        {
                            "tag": tag,
                            "offset": offset,
                            "end": offset + len(rendered),
                            "format_references": refs,
                        }
                    )
                if unknown:
                    math_gaps[id(current)] = unknown
                    anchors.append((current, offset))
                text.write(rendered)
                return
            if tag == "sym":
                # Symbol-font characters are text (±, Ø, ☑ …), not embedded objects.
                symbol = symbol_text(attrs(current))
                if symbol:
                    fields.append({"offset": text.tell(), "tag": tag, **attrs(current)})
                    text.write(symbol)
                    return
            if tag in {
                "txbxContent",
                "blip",
                "imagedata",
                "footnoteReference",
                "endnoteReference",
                "object",
                "chart",
                "relIds",
                "altChunk",
                "sym",
            }:
                anchors.append((current, text.tell()))
                return
            if tag == "t":
                text.write(current.text or "")
            elif tag == "tab":
                text.write("\t")
            elif tag in {"br", "cr"}:
                text.write("\n")
            elif tag == "noBreakHyphen":
                text.write("\u2011")
            elif tag == "softHyphen":
                text.write("\u00ad")
            elif tag in {"pPr", "rPr"}:
                offset = text.tell()
                entry = {"offset": offset, **properties(current)}
                if tag == "rPr":
                    entry["end"] = offset
                formatting.append(entry)
            elif tag in {"instrText", "fldChar"}:
                entry = {
                    "offset": text.tell(),
                    "tag": tag,
                    "text": current.text or "",
                    **attrs(current),
                }
                fields.append(entry)
                kind = attrs(current).get("fldCharType") if tag == "fldChar" else None
                if kind == "begin":
                    open_fields.append([form_field_text(current), False])
                elif kind == "separate" and open_fields:
                    open_fields[-1][1] = True
                elif kind == "end" and open_fields:
                    # Checkbox and dropdown fields have no result runs; Word keeps
                    # their visible state only in ffData.
                    value, has_result = open_fields.pop()
                    if value and not has_result:
                        entry["form_value"] = value
                        text.write(value)
            elif tag == "hyperlink":
                fields.append(
                    {
                        "offset": text.tell(),
                        "tag": tag,
                        **attrs(current),
                        "relationship": self.rels(part).get(attrs(current).get("id"), {}),
                    }
                )
                for child in current:
                    inline(child)
            elif tag == "AlternateContent":
                # OOXML choice and fallback represent the same visible object.
                choice = next((c for c in current if local(c.tag) == "Choice"), None)
                if choice is None:
                    choice = next((c for c in current if local(c.tag) == "Fallback"), None)
                if choice is not None:
                    inline(choice)
            else:
                for child in current:
                    inline(child)

        inline(node)
        block = {"type": "paragraph", "formatting": formatting, "fields": fields, **(context or {})}
        section = self.section(
            part, node, text.getvalue(), "table_cell" if context else "paragraph", parent, [block]
        )
        for anchor, offset in anchors:
            tag = local(anchor.tag)
            if tag in {"blip", "imagedata"}:
                self.image(part, anchor, section.id, offset)
                section.related_ids.append(self.sections[-1].id)
            elif tag == "txbxContent":
                box = self.section(
                    part,
                    anchor,
                    kind="text_box",
                    parent=section.id,
                    metadata={"inline_offset": offset},
                )
                section.related_ids.append(box.id)
                self.blocks(part, anchor, box.id)
            elif tag in {"footnoteReference", "endnoteReference"}:
                note_kind = "footnote" if tag == "footnoteReference" else "endnote"
                target = "word/" + note_kind + "s.xml"
                target = next(
                    (
                        r["target"]
                        for r in self.rels(part).values()
                        if r["type"].endswith("/" + note_kind + "s") and not r["external"]
                    ),
                    target,
                )
                self.pending.append((section, target, note_kind, attrs(anchor).get("id"), offset))
            elif tag in {"oMath", "oMathPara"}:
                self.unsupported(
                    part,
                    anchor,
                    "Formelstruktur nur teilweise als Text erfasst ("
                    + ", ".join(math_gaps[id(anchor)])
                    + "); Formel am Original prüfen.",
                    section.id,
                )
            elif tag == "sym":
                raw = attrs(anchor)
                self.unsupported(
                    part,
                    anchor,
                    "Symbolzeichen ohne bekannte Unicode-Zuordnung "
                    f"(Schrift {raw.get('font', '?')}, Zeichen {raw.get('char', '?')}).",
                    section.id,
                )
            else:
                self.unsupported(
                    part,
                    anchor,
                    "Eingebettetes Objekt ohne unterstützte Bilddarstellung.",
                    section.id,
                )
        # Native DrawingML shapes without a bitmap may carry visual meaning even
        # when their text box was read; explicitly expose that missing rendering.
        for shape in node.iter():
            if local(shape.tag) in {"wsp", "shape"} and not any(
                local(c.tag) in {"blip", "imagedata"} for c in shape.iter()
            ):
                self.unsupported(
                    part,
                    shape,
                    "Native Zeichnungsform nicht visuell gerendert; Text separat erfasst.",
                    section.id,
                )
        self.header_refs(part, node, section)

    def header_refs(self, part, node, section):
        for ref in node.iter():
            if local(ref.tag) in {"headerReference", "footerReference"}:
                relation = self.rels(part).get(attrs(ref).get("id"), {})
                self.pending.append((section, relation.get("target", ""), "part", None, None))

    def table(self, part, node, parent=None):
        grid = [
            attrs(c)
            for grid_node in node
            if local(grid_node.tag) == "tblGrid"
            for c in grid_node
            if local(c.tag) == "gridCol"
        ]
        table = self.section(
            part,
            node,
            kind="table",
            parent=parent,
            blocks=[
                {
                    "type": "table",
                    "grid": grid,
                    "rows": [],
                    "properties": [properties(c) for c in node if local(c.tag) == "tblPr"],
                }
            ],
        )
        for ri, row in enumerate(structural_children(node, "tr")):
            row_data = {
                "id": self.identifier(part, self.paths[id(row)]),
                "index": ri,
                "properties": [properties(c) for c in row if local(c.tag) == "trPr"],
                "cells": [],
            }
            column = 0
            row_properties = next((c for c in row if local(c.tag) == "trPr"), None)
            if row_properties is not None:
                column = next(
                    (
                        int(attrs(c).get("val", "0"))
                        for c in row_properties
                        if local(c.tag) == "gridBefore"
                    ),
                    0,
                )
            for cell in structural_children(row, "tc"):
                cell_id = self.identifier(part, self.paths[id(cell)])
                props = next((c for c in cell if local(c.tag) == "tcPr"), None)
                raw = {local(c.tag): attrs(c) for c in props} if props is not None else {}
                span = int(raw.get("gridSpan", {}).get("val", "1"))
                meta = {
                    "cell_id": cell_id,
                    "table_id": table.id,
                    "row_id": row_data["id"],
                    "row": ri,
                    "column": column,
                    "grid_span": span,
                    "v_merge": raw.get("vMerge", {}).get("val", "continue")
                    if "vMerge" in raw
                    else None,
                    "properties": properties(props) if props is not None else {},
                }
                first = len(self.sections)
                self.blocks(part, cell, table.id, meta)
                if len(self.sections) == first:
                    self.section(part, cell, kind="table_cell", parent=table.id, blocks=[meta])
                row_data["cells"].append(
                    {**meta, "element_ids": [s.id for s in self.sections[first:]]}
                )
                column += span
            table.blocks[0]["rows"].append(row_data)

    def blocks(self, part, node, parent=None, context=None):
        for child in node:
            tag = local(child.tag)
            if tag in {"p", "oMath", "oMathPara"}:
                # Block-level formulas are read like a paragraph, never flattened.
                self.paragraph(part, child, parent, context)
            elif tag == "tbl":
                self.table(part, child, parent)
            elif tag == "sectPr":
                section = self.section(
                    part,
                    child,
                    kind="section_properties",
                    parent=parent,
                    blocks=[properties(child)],
                )
                self.header_refs(part, child, section)
            elif tag == "altChunk":
                self.unsupported(
                    part, child, "Extern eingefügter Inhalt (altChunk) nicht erfasst.", parent
                )
            elif tag == "AlternateContent":
                choice = next((c for c in child if local(c.tag) == "Choice"), None)
                if choice is None:
                    choice = next((c for c in child if local(c.tag) == "Fallback"), None)
                if choice is not None:
                    self.blocks(part, choice, parent, context)
            elif tag not in {"del", "moveFrom", "tcPr", "trPr", "tblPr", "tblGrid"}:
                self.blocks(part, child, parent, context)

    def read(self):
        root = self.xml("word/document.xml")
        namespace = root.tag.split("}")[0].lstrip("{")
        if namespace not in WORD_NAMESPACES:
            raise ValueError("Die DOCX-Datei enthält kein gültiges Word-Dokument.")
        body = next((c for c in root if local(c.tag) == "body"), None)
        if body is None:
            raise ValueError("Die DOCX-Datei enthält keinen Dokumentinhalt.")
        if "word/styles.xml" in self.archive.namelist():
            styles = self.xml("word/styles.xml")
            raw_styles = {attrs(c).get("styleId"): c for c in styles if local(c.tag) == "style"}
            for sid, node in raw_styles.items():
                chain, seen = [], set()
                while node is not None and attrs(node).get("styleId") not in seen:
                    seen.add(attrs(node).get("styleId"))
                    chain.append(properties(node))
                    base = next(
                        (attrs(c).get("val") for c in node if local(c.tag) == "basedOn"), None
                    )
                    node = raw_styles.get(base)
                self.styles[sid] = chain
        if "word/numbering.xml" in self.archive.namelist():
            numbers = self.xml("word/numbering.xml")
            abstracts = {
                attrs(n).get("abstractNumId"): properties(n)
                for n in numbers
                if local(n.tag) == "abstractNum"
            }
            for n in numbers:
                if local(n.tag) == "num":
                    abstract = next(
                        (attrs(c).get("val") for c in n if local(c.tag) == "abstractNumId"), None
                    )
                    self.numbering[attrs(n).get("numId")] = {
                        "numbering": properties(n),
                        "abstract": abstracts.get(abstract),
                    }
        self.blocks("word/document.xml", body)
        # Referenced auxiliary parts have their own source order. They are not
        # falsely inserted as body paragraphs or repeated on invented pages.
        note_roots = {}
        while self.pending:
            source, target, kind, note_id, offset = self.pending.pop(0)
            if target not in self.archive.namelist() or target.startswith("../"):
                self.unprocessed.append(
                    {
                        "element_id": source.id,
                        "reason": "Verknüpfter Word-Inhalt fehlt.",
                        "target": target,
                    }
                )
                continue
            key = (target, kind, note_id)
            if key not in self.read_parts:
                self.read_parts.add(key)
                if target not in note_roots:
                    note_roots[target] = self.xml(target)
                auxiliary = note_roots[target]
                node = (
                    auxiliary
                    if kind == "part"
                    else next(
                        (
                            c
                            for c in auxiliary
                            if local(c.tag) == kind and attrs(c).get("id") == note_id
                        ),
                        None,
                    )
                )
                if node is None:
                    self.unprocessed.append(
                        {"element_id": source.id, "reason": "Fuß-/Endnote fehlt.", "target": target}
                    )
                    continue
                container = self.section(
                    target, node, kind=kind if kind != "part" else local(node.tag)
                )
                self.blocks(target, node, container.id)
            else:
                node = (
                    note_roots[target]
                    if kind == "part"
                    else next(
                        (
                            c
                            for c in note_roots[target]
                            if local(c.tag) == kind and attrs(c).get("id") == note_id
                        ),
                        None,
                    )
                )
                if node is None:
                    continue
            related = self.identifier(target, self.paths[id(node)])
            source.related_ids.append(related)
            source.blocks.append(
                {
                    "type": "reference",
                    "target_id": related,
                    "inline_offset": offset,
                    "note_id": note_id,
                }
            )
        catalogs = {"styles": self.styles, "numbering": self.numbering}
        for section in self.sections:
            for block in section.blocks:
                selected = _resolve_formats(catalogs, _format_references(block))
                if styles := selected.get("styles"):
                    block["style_definitions"] = styles
                if numbering := selected.get("numbering"):
                    block["numbering_definitions"] = numbering
        return self.sections, self.images, self.unprocessed


def original_word_bytes(document, root):
    path = (root / (document.original_path or f"assets/{document.id}/source.docx")).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError(
            "Gespeicherte Word-Originaldatei fehlt. Bitte das Original erneut hochladen."
        )
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != document.sha256:
        raise ValueError(
            "Die gespeicherte Word-Originaldatei stimmt nicht mit der Dokumentversion überein."
        )
    return data


def image_bytes(document, image, root):
    with open_word(original_word_bytes(document, root)) as archive:
        data = archive.read(image.asset_part)
    if hashlib.sha256(data).hexdigest() != image.sha256:
        raise ValueError("Das Originalbild stimmt nicht mit dem importierten Bild überein.")
    return data
