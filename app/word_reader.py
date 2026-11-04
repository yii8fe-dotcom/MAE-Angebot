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

from .models import DocumentImage, Section

WORD_IMPORT_VERSION = "word-ooxml-v2"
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
    return {
        "tag": local(node.tag),
        "attributes": attrs(node),
        "children": [properties(c) for c in node],
    }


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
        text, anchors, formatting, fields = [], [], [], []

        def inline(current):
            tag = local(current.tag)
            if tag in {"del", "moveFrom"}:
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
                anchors.append((current, sum(len(t) for t in text)))
                return
            if tag == "t":
                text.append(current.text or "")
            elif tag == "tab":
                text.append("\t")
            elif tag in {"br", "cr"}:
                text.append("\n")
            elif tag == "noBreakHyphen":
                text.append("\u2011")
            elif tag == "softHyphen":
                text.append("\u00ad")
            elif tag in {"pPr", "rPr"}:
                formatting.append({"offset": sum(len(t) for t in text), **properties(current)})
            elif tag in {"instrText", "fldChar"}:
                fields.append(
                    {
                        "offset": sum(len(t) for t in text),
                        "tag": tag,
                        "text": current.text or "",
                        **attrs(current),
                    }
                )
            elif tag == "hyperlink":
                fields.append(
                    {
                        "offset": sum(len(t) for t in text),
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
        style_ids = {
            attrs(c).get("val") for c in node.iter() if local(c.tag) in {"pStyle", "rStyle"}
        }
        block["style_definitions"] = {
            sid: self.styles[sid] for sid in sorted(style_ids, key=str) if sid in self.styles
        }
        num_ids = {attrs(c).get("val") for c in node.iter() if local(c.tag) == "numId"}

        def numbering_ids(value):
            if isinstance(value, dict):
                if value.get("tag") == "numId":
                    num_ids.add(value.get("attributes", {}).get("val"))
                for child in value.values():
                    numbering_ids(child)
            elif isinstance(value, list):
                for child in value:
                    numbering_ids(child)

        numbering_ids(block["style_definitions"])
        block["numbering_definitions"] = {
            nid: self.numbering[nid] for nid in sorted(num_ids, key=str) if nid in self.numbering
        }
        section = self.section(
            part, node, "".join(text), "table_cell" if context else "paragraph", parent, [block]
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
            if tag == "p":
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
