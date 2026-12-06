"""Lossless source partitioning and exhaustive, ranked evidence packets."""

import hashlib
import json
import re
from itertools import pairwise

from app.domain.evidence_models import SourceCitation, SourceFragment
from app.infrastructure import quote_match
from app.infrastructure.diagnostics.diagnostics import record
from app.infrastructure.validation_feedback import combine_errors, invalid_field


def fingerprint(value) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def review_source_fingerprint(project, requirement_id: str, supplier_id: str) -> str:
    """Bind a human finding to factual sources, independently of model and weights."""
    requirement = next((r for r in project.requirements if r.id == requirement_id), None)
    supplier = next((s for s in project.suppliers if s.id == supplier_id), None)
    if requirement is None or supplier is None:
        raise ValueError(
            "Eine fachliche Prüfung benötigt eine bekannte Anforderung und einen Lieferanten."
        )
    offer_ids = set(getattr(supplier, "document_ids", [])) | {supplier.document_id}
    references = [d for d in project.documents if d.active and d.kind == "reference"]
    offers = [d for d in project.documents if d.active and d.kind == "offer" and d.id in offer_ids]
    if not references or not offers:
        raise ValueError("Eine fachliche Prüfung benötigt aktive Referenz- und Angebotsquellen.")

    def source_versions(documents):
        return [
            {"id": d.id, "sha256": d.sha256, "revision": d.revision}
            for d in sorted(documents, key=lambda value: value.id)
        ]

    return fingerprint(
        {
            "version": "human-review-sources-v1",
            "requirement": {
                **{
                    name: getattr(requirement, name, "")
                    for name in ("id", "title", "text", "conditions", "priority")
                },
                "evidence": sorted(
                    [e.model_dump() for e in requirement.evidence],
                    key=lambda e: (e["document_id"], e["section_id"], e["quote"]),
                ),
            },
            "supplier_id": supplier.id,
            "reference": source_versions(references),
            "offers": source_versions(offers),
        }
    )


def token_upper_bound(text: str) -> int:
    """UTF-8 bytes bound byte-based tokenization without guessing chars/token."""
    return len(text.encode("utf-8"))


def normalized(text: str) -> str:
    return " ".join(text.split())


def partition_text(text: str, max_bytes: int, overlap: int = 128):
    if max_bytes < 16:
        raise ValueError("Das Quellenbudget ist zu klein; keine Inhalte wurden gekürzt.")
    if not text:
        return [(0, 0, "")]
    parts, start = [], 0
    while start < len(text):
        low, high = start + 1, len(text)
        while low <= high:
            middle = (low + high) // 2
            if token_upper_bound(text[start:middle]) <= max_bytes:
                low = middle + 1
            else:
                high = middle - 1
        end = high
        if end <= start:
            raise ValueError("Ein Quellenzeichen überschreitet das Arbeitspaketbudget.")
        if end < len(text):
            # Prefer intact paragraphs, rows and sentences; retain overlap at hard boundaries.
            candidates = [
                m.end() + start for m in re.finditer(r"\n\s*\n|\n|[.!?](?:\s+|$)", text[start:end])
            ]
            usable = [point for point in candidates if point - start >= (end - start) // 2]
            if usable:
                end = usable[-1]
            else:
                # A long sentence/table cell can still end at a complete word.
                words = [m.end() + start for m in re.finditer(r"\s+", text[start:end])]
                usable_words = [point for point in words if point - start >= (end - start) // 2]
                if usable_words:
                    end = usable_words[-1]
        parts.append((start, end, text[start:end]))
        if end == len(text):
            break
        previous = start
        start = end - min(overlap, max(0, (end - start) // 4))
        # Keep the overlap, but do not manufacture a truncated opening word.
        # A token spanning the whole packet still needs the hard boundary for progress.
        if start < end:
            boundary = start
            while boundary > previous and not text[boundary - 1].isspace():
                boundary -= 1
            if boundary > previous:
                start = boundary
    return parts


def document_fragments(document, max_bytes: int) -> list[SourceFragment]:
    fragments = []
    for section in document.sections:
        provenance = {
            key: getattr(section, key)
            for key in ("page_number", "block_id", "heading_path", "source_coordinates", "kind")
            if getattr(section, key, None) is not None
        }
        provenance.update(
            document_revision=getattr(document, "revision", 1), sha256=document.sha256
        )
        if getattr(section, "reader_metadata", None):
            provenance["reader_metadata"] = section.reader_metadata
        for key in ("source_part", "source_path", "parent_id", "related_ids", "blocks"):
            value = getattr(section, key, None)
            if value:
                provenance[key] = value
        # Header context never changes or impersonates the fragment's original character span.
        contexts = []
        for match in re.finditer(r"(?m)^\|[^\n]*\n\|[-: |]+\|[^\n]*(?:\n|$)", section.text):
            table_end = match.end()
            for line in section.text[table_end:].splitlines(keepends=True):
                if not line.lstrip().startswith("|"):
                    break
                table_end += len(line)
            contexts.append(
                {
                    "section_id": section.id,
                    "start": match.start(),
                    "end": match.end(),
                    "text": match.group(),
                    "role": "table_header_context",
                    "table_end": table_end,
                }
            )
        if getattr(section, "blocks", None):
            provenance["canonical_block_ids"] = [
                str(b.get("id", b.get("block_id", i))) for i, b in enumerate(section.blocks)
            ]
            for index, block in enumerate(section.blocks):
                header = block.get("headers") or block.get("column_headers")
                if header:
                    contexts.append(
                        {
                            "section_id": section.id,
                            "block_id": str(block.get("id", index)),
                            "value": header,
                            "role": "canonical_table_header_context",
                        }
                    )
        for start, end, text in partition_text(section.text, max_bytes):
            identity = [document.id, document.sha256, section.id, start, end, text]
            local_provenance = dict(provenance)
            # Only the table crossing this span needs its header repeated. Canonical
            # headers without character offsets remain explicitly labelled context.
            headers = [
                context
                for context in contexts
                if "table_end" not in context
                or (context["start"] < end and context["table_end"] > start)
            ]
            if headers:
                local_provenance["table_context"] = headers
            fragments.append(
                SourceFragment(
                    id="fragment-" + fingerprint(identity)[:24],
                    document_id=document.id,
                    section_id=section.id,
                    label=section.label,
                    kind=document.kind,
                    text=text,
                    start=start,
                    end=end,
                    provenance=local_provenance,
                )
            )
    return fragments


def model_source_fields(value):
    """Strip reader bookkeeping and empty metadata fields, preserving positional table data."""
    if isinstance(value, list):
        return [model_source_fields(item) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: field
        for key, item in value.items()
        if key
        not in {
            "reader_metadata",
            "reading_attempts",
            "document_revision",
            "revision",
            "sha256",
            "fingerprint",
        }
        and not key.endswith(("_sha256", "_fingerprint"))
        and (field := model_source_fields(item)) not in (None, "", [], {})
    }


def table_rows_for(blocks, present):
    """Keep the table rows whose cells hold elements of this packet.

    A Word table is one element without text whose blocks list every row and
    cell; each cell's content is its own element with row/column metadata.
    Sending all rows with every packet made large tables unsendable under the
    packet cap. Rows of other packets are only counted, never shown as content.
    """
    result = []
    for block in blocks:
        rows = block.get("rows") if isinstance(block, dict) else None
        if not isinstance(rows, list) or block.get("type") != "table":
            result.append(block)
            continue
        kept = []
        for row in rows:
            cells = [
                cell
                for cell in row.get("cells", ())
                if isinstance(cell, dict) and present.intersection(cell.get("element_ids", ()))
            ]
            if cells:
                kept.append({**row, "cells": cells})
        trimmed = {**block, "rows": kept}
        if len(kept) < len(rows):
            trimmed["rows_in_other_packets"] = len(rows) - len(kept)
        result.append(trimmed)
    return result


def fragment_payload(fragment, present=None):
    """`present`: section IDs sent in the same packet, to scope table rows."""
    data = model_source_fields(fragment.model_dump())
    provenance = data.get("provenance", {})
    if present is not None and provenance.get("blocks"):
        provenance["blocks"] = table_rows_for(provenance["blocks"], present)
    if provenance.get("kind") == "text":
        del provenance["kind"]
    if not provenance:
        data.pop("provenance", None)
    return data


def fragment_payloads(fragments):
    fragments = list(fragments)
    present = {i for f in fragments if (i := getattr(f, "section_id", None))}
    return [fragment_payload(f, present) for f in fragments]


def rank_fragments(query: str, fragments: list[SourceFragment]) -> list[SourceFragment]:
    """Ranking changes order only: every fragment remains in the result."""
    terms = set(re.findall(r"\w+", query.casefold()))
    ranked = sorted(
        enumerate(fragments),
        key=lambda pair: (
            -len(terms.intersection(re.findall(r"\w+", pair[1].text.casefold()))),
            pair[0],
        ),
    )
    return [fragment for _, fragment in ranked]


def validate_citations(citations: list[SourceCitation], fragments: list[SourceFragment]):
    errors = []
    for index, citation in enumerate(citations):
        try:
            _validate_citation(index, citation, fragments)
        except ValueError as error:
            errors.append(error)
    if errors:
        raise errors[0] if len(errors) == 1 else combine_errors(errors)


def citation_texts(fragment):
    yield fragment.text
    for context in fragment.provenance.get("table_context", []):
        if (
            context.get("role") == "table_header_context"
            and context.get("section_id") == fragment.section_id
        ):
            yield context["text"]


def _validate_citation(index, citation, fragments):
    """Raise for the first violated rule of ONE citation; other citations are checked too."""
    if not any(f.document_id == citation.document_id for f in fragments):
        raise invalid_field(
            "Die zitierte Dokument-ID liegt außerhalb des übergebenen Quellenpakets.",
            "evidence",
            index,
            "document_id",
            rule="known_source_document",
            model_reason="The cited document_id is outside the supplied source package.",
        )
    matches = [
        f
        for f in fragments
        if f.document_id == citation.document_id and f.section_id == citation.section_id
    ]
    original_texts = [text for f in matches for text in citation_texts(f)]
    # The accepted citation carries the ORIGINAL passage (see quote_match), so later
    # containment checks and the result view see document text, not model wording.
    found = quote_match.locate(citation.quote, original_texts)
    if found is None:
        # The same passage under a neighbouring section ID of the same document.
        others = (
            f
            for f in fragments
            if f.document_id == citation.document_id and f.section_id != citation.section_id
        )
        for fragment in others:
            if moved := quote_match.locate(citation.quote, citation_texts(fragment)):
                citation.section_id = fragment.section_id
                found = (moved[0], "relocated")
                break
    if found is None and matches:
        passage = quote_match.anchor(citation.quote, original_texts)
        found = (passage, "anchor") if passage is not None else None
    if found is not None:
        citation.quote, level = found
        if level != "exact":
            record("citation.tolerant_match", match_level=level)
        return
    if not matches:
        raise invalid_field(
            "Die zitierte Abschnitts-ID gehört nicht zum angegebenen Dokument im Quellenpaket.",
            "evidence",
            index,
            "section_id",
            rule="known_source_section",
            model_reason="The cited section_id does not belong to that document in the source package.",
        )
    raise invalid_field(
        "Das Zitat ist leer oder liegt außerhalb der angegebenen Originalstelle; erforderlich ist ein zusammenhängender Text (Leerraum wird normalisiert).",
        "evidence",
        index,
        "quote",
        rule="nonempty_exact_source_quote",
        model_reason="The quote must be a nonempty contiguous original substring of the cited source; whitespace is normalized.",
    )


def unique_citations(citations: list[SourceCitation]) -> list[SourceCitation]:
    found = {}
    for citation in citations:
        found.setdefault(
            (citation.document_id, citation.section_id, normalized(citation.quote)), citation
        )
    return list(found.values())


def assert_complete_coverage(fragments: list[SourceFragment], documents, *, disjoint=False):
    by_section = {}
    for fragment in fragments:
        key = (fragment.document_id, fragment.section_id)
        by_section.setdefault(key, []).append((fragment.start, fragment.end))
    for document in documents:
        for section in document.sections:
            spans = sorted(by_section.get((document.id, section.id), []))
            if disjoint and (
                len(spans) != len(set(spans))
                or any(current[0] < previous[1] for previous, current in pairwise(spans))
            ):
                raise invalid_field(
                    f"Mehrfach zugeordnete Hauptstelle in {document.id}/{section.id}.", "parts"
                )
            cursor = 0
            for start, end in spans:
                if start > cursor:
                    raise invalid_field(
                        f"Lücke in {document.id}/{section.id} ab Zeichen {cursor}.", "parts"
                    )
                cursor = max(cursor, end)
            if not spans or cursor != len(section.text):
                raise invalid_field(
                    f"Unvollständige Abdeckung von {document.id}/{section.id} ab Zeichen {cursor}.",
                    "parts",
                )
