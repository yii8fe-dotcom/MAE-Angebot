"""Reading order of the specification and short references, without touching stored order."""

import io

from openpyxl import load_workbook

from app.adapters.outbound.reporting.exports import catalog_workbook
from app.domain.models import Evidence, Requirement, Section
from app.domain.requirement_order import (
    display_order,
    find_requirements,
    results_in_display_order,
    short_references,
    source_locations,
)
from tests.application.evaluation.test_scoring import project_fixture


def requirement(identifier, *quotes):
    return Requirement(
        id=identifier,
        title=identifier,
        text=identifier,
        source="",
        evidence=[Evidence(document_id="ref", section_id=s, quote=q) for s, q in quotes],
    )


def project_with(*requirements):
    project = project_fixture()
    reference = next(d for d in project.documents if d.id == "ref")
    reference.name = "Lastenheft.pdf"
    reference.sections = [
        Section(id="p1", label="Seite 1", text="Alpha muss.\nBeta muss.", page_number=1),
        Section(id="p2", label="Seite 2", text="Gamma muss.", page_number=2),
    ]
    project.requirements = list(requirements)
    return project


def test_requirements_follow_the_first_quote_in_the_specification():
    project = project_with(
        requirement("gamma", ("p2", "Gamma muss.")),
        requirement("manual"),
        # Line breaks and spacing in the quote do not hide its place.
        requirement("beta", ("p1", "Beta   muss.")),
        requirement("alpha", ("p2", "Gamma muss."), ("p1", "Alpha muss.")),
        requirement("unknown", ("p9", "Fehlt.")),
    )
    stored = [r.id for r in project.requirements]
    assert [r.id for r in display_order(project)] == ["alpha", "beta", "gamma", "manual", "unknown"]
    assert [r.id for r in project.requirements] == stored
    located = source_locations(project)
    assert located["alpha"][1:] == (1, "Lastenheft.pdf")
    assert located["gamma"][1] == 2
    assert "manual" not in located and "unknown" not in located


def test_excel_catalogue_uses_the_reading_order():
    project = project_with(
        requirement("gamma", ("p2", "Gamma muss.")), requirement("alpha", ("p1", "Alpha muss."))
    )
    sheet = load_workbook(io.BytesIO(catalog_workbook(project))).active
    assert [row[0] for row in sheet.iter_rows(min_row=2, values_only=True)] == ["alpha", "gamma"]


def test_short_references_grow_only_as_far_as_needed():
    requirements = [
        requirement("ref-abcdef01" + "0" * 16),
        requirement("ref-abcdef02" + "0" * 16),
        requirement("ref-123456" + "f" * 18),
        requirement("mandatory:m1"),
    ]
    # One length for the whole comparison, so references line up in lists.
    assert list(short_references(requirements).values()) == [
        "ref-abcdef01",
        "ref-abcdef02",
        "ref-123456ff",
        "mandatory:m1",
    ]
    assert short_references(requirements[2:3])[requirements[2].id] == "ref-123456"


def test_requirements_are_found_by_full_id_or_unique_start():
    requirements = [
        requirement("ref-abcdef01" + "0" * 16),
        requirement("ref-abcdef02" + "0" * 16),
        requirement("mandatory:m1"),
    ]
    assert find_requirements(requirements, "ref-abcdef01") == requirements[:1]
    assert find_requirements(requirements, "ABCDEF02") == requirements[1:2]
    assert find_requirements(requirements, " [mandatory:m1] ") == requirements[2:]
    assert find_requirements(requirements, "ref-abcdef0") == requirements[:2]
    assert find_requirements(requirements, "ref-abc") == []


def test_readable_catalogue_ids_starting_with_ref_stay_whole():
    requirements = [requirement("ref-ventil:01"), requirement("ref-abcdef01" + "0" * 16)]
    assert short_references(requirements)["ref-ventil:01"] == "ref-ventil:01"
    assert find_requirements(requirements, "ref-ventil:01") == requirements[:1]
    assert find_requirements(requirements, "ref-vent") == []


def test_quotes_are_located_like_the_browser_does():
    # casefold() would turn "Maße" into "masse" and place the quote too early; the
    # browser compares with toLowerCase(), so both sides sort alike.
    project = project_with(requirement("temperatur", ("p1", "Temperatur")))
    reference = next(d for d in project.documents if d.id == "ref")
    reference.sections[0].text = "Maße 10 mm. Temperatur 40 °C. Masse 3 kg."
    project.requirements.append(requirement("masse", ("p1", "Masse")))
    assert [r.id for r in display_order(project)] == ["temperatur", "masse"]


def test_judgments_are_listed_in_reading_order_then_by_supplier():
    project = project_with(
        requirement("gamma", ("p2", "Gamma muss.")), requirement("alpha", ("p1", "Alpha muss."))
    )
    project.results = [
        result.model_copy(update={"requirement_id": rid, "supplier_id": sid})
        for rid, sid in [("alpha", "b"), ("gamma", "a"), ("alpha", "a"), ("unknown", "a")]
        for result in project.results[:1]
    ]
    assert [(r.requirement_id, r.supplier_id) for r in results_in_display_order(project)] == [
        ("alpha", "a"),
        ("alpha", "b"),
        ("gamma", "a"),
        ("unknown", "a"),
    ]


def test_a_short_reference_never_reads_like_another_full_id():
    requirements = [requirement("ref-abcdef"), requirement("ref-abcdef" + "1" * 18)]
    short = short_references(requirements)
    assert short["ref-abcdef"] == "ref-abcdef"
    assert short[requirements[1].id] == "ref-abcdef1"
    assert find_requirements(requirements, "ref-abcdef1") == requirements[1:]
