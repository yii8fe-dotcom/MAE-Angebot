"""Places of the specification that no extracted requirement refers to."""

from app.domain.evidence_models import AtomicRequirementRecord, SourceCitation
from app.domain.models import Document, Project, Run, Section
from app.domain.requirement_coverage import uncovered_statements


def project(*pages, requirements=(), kind="reference"):
    document = Document(
        id="doc",
        name="Lastenheft.pdf",
        kind=kind,
        sha256="x",
        size=1,
        page_count=len(pages),
        reader="copilot_vision",
        sections=[
            Section(id=f"p{n}", label=f"Seite {n}", text=text, page_number=n)
            for n, text in enumerate(pages, 1)
        ],
    )
    result = Project(
        name="Test", is_demo=False, documents=[document], requirements=[], suppliers=[], run=Run()
    )
    result.analysis.extracted_requirements = [
        AtomicRequirementRecord(
            id=f"r{i}",
            title=text,
            text=text,
            evidence=[SourceCitation(document_id="doc", section_id=section, quote=quote)],
        )
        for i, (section, quote, text) in enumerate(requirements)
    ]
    return result


def checked(value):
    return uncovered_statements(value.documents, value.analysis.extracted_requirements)


def found(value):
    return [(s["section_id"], s["text"], s["reason"]) for s in checked(value)["places"]]


CITED = ("p1", "Die Anlage muss leise sein.", "Die Anlage muss leise sein.")


def test_only_uncited_binding_statements_and_measured_values_are_listed():
    page = (
        "## Lärm\n\nDie Anlage muss leise sein. Der Schaltschrank ist abschließbar auszuführen. "
        "Die Halle steht in Ulm.\n\n- Die Spannung beträgt 400 V.\n- Farbe nach Wahl\n"
    )
    value = project(page, requirements=[CITED])
    assert found(value) == [
        ("p1", "Der Schaltschrank ist abschließbar auszuführen.", "binding"),
        ("p1", "Die Spannung beträgt 400 V.", "measure"),
    ]
    assert checked(value)["checked"] == 3


def test_table_rows_are_checked_one_by_one():
    page = (
        "| Merkmal | Wert |\n| --- | --- |\n| Taktzeit | 28 s |\n| Betriebsdruck | 6 bar |\n\n"
        "<table><tr><td>Nutzlast</td><td>12 kg</td></tr></table>\n\nDie Anlage muss leise sein."
    )
    value = project(page, requirements=[CITED, ("p1", "| Taktzeit | 28 s |", "Takt")])
    assert [text for _, text, _ in found(value)] == ["Betriebsdruck | 6 bar", "Nutzlast | 12 kg"]


def test_a_quote_spanning_whitespace_or_several_sentences_covers_them():
    page = "Die Anlage\nmuss leise sein. Sie muss sicher sein. Sie muss sauber sein."
    quote = "muss leise sein. Sie muss sicher sein."
    assert [t for _, t, _ in found(project(page, requirements=[("p1", quote, "Anlage")]))] == [
        "Sie muss sauber sein."
    ]


def test_a_statement_reworded_in_a_requirement_is_not_listed():
    page = "Die Anlage muss leise sein. Der Betriebsdruck soll 6 bar betragen."
    same = ("p1", "Die Anlage muss leise sein.", "Betriebsdruck von 6 bar betragen")
    other = ("p1", "Die Anlage muss leise sein.", "Betriebsdruck von 8 bar betragen")
    assert not found(project(page, requirements=[same]))
    assert len(found(project(page, requirements=[other]))) == 1


def test_repeated_page_notes_appear_once_and_never_when_one_is_cited():
    note = "Alle Maße müssen geprüft werden."
    assert (
        len(
            found(
                project(
                    note,
                    note,
                    "Die Anlage muss leise sein.",
                    requirements=[("p3", "Die Anlage muss leise sein.", "Lärm")],
                )
            )
        )
        == 1
    )
    assert not found(project(note, note, requirements=[("p2", note, "Maße")]))


def test_abbreviations_do_not_cut_a_statement():
    page = "Kabel, z. B. Typ A, müssen bzw. sollen max. 5 m lang sein."
    [(_, text, _)] = found(
        project(
            page,
            "Die Anlage muss leise sein.",
            requirements=[("p2", "Die Anlage muss leise sein.", "Lärm")],
        )
    )
    assert text == page


def test_without_extracted_requirements_there_is_nothing_to_compare():
    empty = checked(project("Die Anlage muss leise sein."))
    assert empty == {"available": False, "checked": 0, "places": []}


def test_drawing_dimensions_alone_are_no_statement():
    page = "Die Anlage muss leise sein.\n\n## Visuelle Beschreibung\n\nDie Breite beträgt 400 mm."
    assert not found(project(page, requirements=[CITED]))
