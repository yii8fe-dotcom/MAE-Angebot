from itertools import pairwise

import pytest

from app.application.analysis.retrieval import (
    assert_complete_coverage,
    document_fragments,
    partition_text,
    rank_fragments,
    token_upper_bound,
    validate_citations,
)
from app.domain.evidence_models import SourceCitation
from app.domain.models import Document, Section


def document(text):
    return Document(
        id="doc",
        name="fixture.txt",
        kind="offer",
        sha256="test",
        size=len(text),
        sections=[Section(id="p1", label="Seite 1", text=text, page_number=1)],
    )


def test_unicode_partitions_are_exact_and_complete_with_semantic_boundaries():
    text = ("Genauigkeit ±0,005 mm für Größe Ä.\n\n" * 30) + "最后一行🙂"
    fragments = document_fragments(document(text), 180)
    assert len(fragments) > 3
    assert all(f.text == text[f.start : f.end] for f in fragments)
    assert all(token_upper_bound(f.text) <= 180 for f in fragments)
    assert any(f.text.endswith("\n") for f in fragments[:-1])
    assert_complete_coverage(fragments, [document(text)])
    with pytest.raises(ValueError, match="Lücke|nicht alle"):
        assert_complete_coverage(fragments[:1] + fragments[3:], [document(text)])


@pytest.mark.parametrize("overlap", [0, 32, 128])
def test_packet_overlap_does_not_cut_ordinary_words(overlap):
    text = "Die Achse ist beschriftet und zeigt technische Größen sowie Grenzwerte " * 15
    parts = partition_text(text, 128, overlap=overlap)
    for index, (start, end, part) in enumerate(parts):
        assert part == text[start:end] and token_upper_bound(part) <= 128
        assert start == 0 or text[start - 1].isspace()
        assert end == len(text) or text[end - 1].isspace()
        if index:
            assert parts[index - 1][0] < start <= parts[index - 1][1]
            if overlap == 0:
                assert start == parts[index - 1][1]
    assert parts[0][0] == 0 and parts[-1][1] == len(text)


def test_unbreakable_unicode_tokens_still_progress_with_exact_coverage():
    text = "标" * 500 + " plain " + "x" * 300
    fragments = document_fragments(document(text), 64)
    assert all(
        f.text == text[f.start : f.end] and token_upper_bound(f.text) <= 64 for f in fragments
    )
    assert all(left.start < right.start for left, right in pairwise(fragments))
    assert_complete_coverage(fragments, [document(text)])


def test_rank_does_not_drop_late_exception_or_empty_section():
    doc = document("Taktzeit ist 9 Sekunden.\n" * 20 + "Ausnahme: 12 Sekunden gelten verbindlich.")
    doc.sections.append(Section(id="empty", label="Leerseite", text=""))
    fragments = document_fragments(doc, 150)
    ranked = rank_fragments("Taktzeit", fragments)
    assert {f.id for f in ranked} == {f.id for f in fragments}
    assert any("verbindlich" in f.text for f in ranked)
    assert any(f.text == "" for f in ranked)
    assert_complete_coverage(ranked, [doc])


def test_citations_must_come_from_actual_packet_not_another_fragment():
    doc = document("Erste nachweisbare Aussage. " * 8 + "Nur im letzten Abschnitt vorhanden.")
    fragments = document_fragments(doc, 100)
    valid = SourceCitation(document_id="doc", section_id="p1", quote=fragments[0].text[:20])
    validate_citations([valid], [fragments[0]])
    invalid = SourceCitation(
        document_id="doc", section_id="p1", quote="Nur im letzten Abschnitt vorhanden."
    )
    with pytest.raises(ValueError, match="außerhalb"):
        validate_citations([invalid], [fragments[0]])
    with pytest.raises(ValueError, match="außerhalb"):
        validate_citations([valid.model_copy(update={"document_id": "other_supplier"})], fragments)


def test_table_header_context_preserves_original_span_and_provenance():
    text = "| Variante | Taktzeit |\n|---|---|\n" + "| Standard | 12 Sekunden |\n" * 20
    doc = document(text)
    doc.sections[0].heading_path = ["Technik", "Leistung"]
    fragments = document_fragments(doc, 180)
    assert fragments[-1].provenance["table_context"][0]["text"] == text[:34]
    assert fragments[-1].provenance["heading_path"] == ["Technik", "Leistung"]
    assert fragments[-1].text == text[fragments[-1].start : fragments[-1].end]
    assert partition_text("", 32) == [(0, 0, "")]
    validate_citations(
        [SourceCitation(document_id="doc", section_id="p1", quote="| Variante | Taktzeit |")],
        [fragments[-1]],
    )


def test_unrelated_table_headers_are_not_repeated_in_other_tables():
    first = "| Variante | Taktzeit |\n|---|---|\n" + "| A | 12 s |\n" * 30
    second = "\nService:\n| Region | Frist |\n|---|---|\n" + "| EU | 24 h |\n" * 30
    fragments = document_fragments(document(first + second), 100)
    headers = fragments[-1].provenance["table_context"]
    assert len(headers) == 1 and "Region" in headers[0]["text"]
    assert "Taktzeit" not in headers[0]["text"]
