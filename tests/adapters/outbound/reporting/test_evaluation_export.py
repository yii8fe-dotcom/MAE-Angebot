import io
import json
import warnings
import xml.etree.ElementTree as ET
from pathlib import Path
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook

from app.adapters.outbound.documents.matrix_import import REQUIRED_SHEETS, create_configuration
from app.adapters.outbound.persistence.matrix_standard import bundled_template
from app.adapters.outbound.reporting.evaluation_export import (
    HEADERS,
    NS,
    _template_parts,
    evaluation_workbook,
)
from app.application.workflow.demo import create_demo
from app.domain.matrix_models import GROUPS, MandatoryReview, ScoreReview
from app.domain.models import Supplier


def evaluated_project(profile="cgp-01", supplier_count=3):
    project = create_demo()
    project.name = "TEST – Ausgefüllte Evaluationsmatrix"
    project.matrix = create_configuration(bundled_template(), profile)
    project.requirements = []
    project.results = []
    project.suppliers = [
        Supplier(id=f"s{i}", name=f"TEST Lieferant {i + 1}", document_id=f"d{i}")
        for i in range(supplier_count)
    ]
    for index, supplier in enumerate(project.suppliers):
        for criterion in project.matrix.criteria:
            project.matrix.scores.append(
                ScoreReview(
                    supplier_id=supplier.id,
                    criterion_id=criterion.id,
                    points=max(0, 10 - 2 * index),
                    rationale=f"Testbewertung {10 - 2 * index}/10; keine echten Angebotsdaten.",
                    confirmed=True,
                )
            )
        for gate in project.matrix.mandatory:
            project.matrix.mandatory_reviews.append(
                MandatoryReview(
                    supplier_id=supplier.id,
                    mandatory_id=gate.id,
                    status="fulfilled",
                    confirmed=True,
                )
            )
    return project


def read(data, formulas=False):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return load_workbook(io.BytesIO(data), data_only=not formulas)


def test_original_layout_parts_and_cached_calculations_are_preserved():
    project = evaluated_project()
    data = evaluation_workbook(project)
    assert evaluation_workbook(project) == data
    with ZipFile(io.BytesIO(data)) as output:
        originals = _template_parts()
        assert set(output.namelist()) == set(originals)
        for name, content in originals.items():
            if not name.startswith("xl/worksheets/sheet"):
                assert output.read(name) == content, name
        assert output.read("xl/worksheets/sheet2.xml") == originals["xl/worksheets/sheet2.xml"]
        for number in (1, 3, 4, 5, 6, 7):
            path = f"xl/worksheets/sheet{number}.xml"
            before, after = ET.fromstring(originals[path]), ET.fromstring(output.read(path))
            ns = {"x": NS}
            assert ET.tostring(before.find("x:mergeCells", ns)) == ET.tostring(
                after.find("x:mergeCells", ns)
            )
            assert {c.get("r"): c.get("s") for c in before.findall(".//x:c", ns)} == {
                c.get("r"): c.get("s") for c in after.findall(".//x:c", ns)
            }
    book = read(data)
    assert book.sheetnames == list(REQUIRED_SHEETS)
    sheet = book["06_Evaluation"]
    assert sheet["A1"].value == "Decision Matrix - Supplier Evaluation"
    for column, score, malus in (("E", 1000, 0), ("G", 800, 0.025), ("I", 600, 0.05)):
        assert sheet[f"{column}58"].value == pytest.approx(score)
        assert sheet[f"{column}60"].value == pytest.approx(malus)
    assert sheet["E8"].value == 10
    assert sheet["G8"].value == 8
    assert sheet["F8"].value == project.matrix.scores[0].rationale
    assert sheet["K4"].value is None and sheet["K58"].value is None
    assert book["01_General_Data"]["B13"].value == "TEST Lieferant 1"
    assert sheet["D6"].value == 0.375
    assert not [
        (s.title, c.coordinate) for s in book for row in s for c in row if c.data_type == "e"
    ]
    formulas = read(data, formulas=True)["06_Evaluation"]
    assert formulas["E58"].data_type == "f"
    assert "ISNUMBER(E8:E17)" in formulas["E18"].value
    assert "MIN" in formulas["E60"].value


def test_changed_weights_profile_eight_suppliers_and_literal_text():
    project = evaluated_project("cgp-04", 8)
    scenario = project.matrix.scenarios[0]
    scenario.mode = "direct"
    scenario.main = {"quality": 0.4, "performance": 0.3, "service": 0.1, "supplier": 0.2}
    quality = [c for c in project.matrix.criteria if c.group_id == "quality"]
    scenario.sub.update({c.id: (1 if i == 0 else 0) for i, c in enumerate(quality)})
    project.suppliers[0].name = '=HYPERLINK("unsafe","text")'
    project.matrix.scores[0].rationale = "+Literal test rationale"
    data = evaluation_workbook(project)
    book = read(data)
    assert book["01_General_Data"]["L7"].value == project.matrix.template.profiles[3].name
    assert book["01_General_Data"]["R27"].value == 0.4
    assert book["02_Criterion_Quality"]["R5"].value == 1
    assert book["02_Criterion_Quality"]["R6"].value == 0
    assert book["06_Evaluation"]["D6"].value == 0.4
    assert book["06_Evaluation"]["C8"].value == quality[0].title
    assert book["06_Evaluation"]["E4"].value == project.suppliers[0].name
    assert book["06_Evaluation"]["F8"].value == "+Literal test rationale"
    assert read(data, formulas=True)["06_Evaluation"]["E4"].data_type == "s"
    assert book["06_Evaluation"]["S4"].value == "TEST Lieferant 8"
    assert not any(book["06_Evaluation"].column_dimensions[c].hidden for c in "KLMNOPQRST")
    assert book["06_Evaluation"]["E18"].value == pytest.approx(400)
    assert book["06_Evaluation"]["E58"].value == pytest.approx(1000)


def test_missing_points_stay_blank_with_partial_totals_and_provisional_common_malus():
    project = evaluated_project()
    project.matrix.scores[0].points = None
    project.matrix.scores[0].confirmed = False
    sheet = read(evaluation_workbook(project))["06_Evaluation"]
    assert sheet["E8"].value is None
    assert sheet["E18"].value > 0 and sheet["E58"].value < 1000
    assert "Bestätigung offen" not in (sheet["F8"].value or "")
    assert "Vorläufig" in sheet["E4"].value and "gemeinsame Basis" in sheet["E4"].value
    assert [sheet[f"{c}60"].value for c in "EGI"] == pytest.approx([0, 0.025, 0.05])
    assert sheet["C58"].value == "Punkte / Teilsumme"
    assert "vorläufig" in sheet["C60"].value


def test_comparison_cache_and_formula_use_shared_subset_instead_of_unequal_totals():
    project = evaluated_project(supplier_count=2)
    quality = [c for c in project.matrix.criteria if c.group_id == "quality"]
    excluded = {quality[0].id, quality[1].id}
    for review in project.matrix.scores:
        if (review.supplier_id == "s0" and review.criterion_id == quality[0].id) or (
            review.supplier_id == "s1" and review.criterion_id == quality[1].id
        ):
            review.points = None
    data = evaluation_workbook(project)
    cached, formulas = read(data)["06_Evaluation"], read(data, formulas=True)["06_Evaluation"]
    shared_weight = sum(
        project.matrix.scenarios[0].main[c.group_id] * project.matrix.scenarios[0].sub[c.id]
        for c in project.matrix.criteria
        if c.active and c.id not in excluded
    )
    assert cached["V58"].value == pytest.approx(1000 * shared_weight)
    assert cached["W58"].value == pytest.approx(800 * shared_weight)
    assert "E8*" not in formulas["V58"].value and "E9*" not in formulas["V58"].value
    assert "$V$58" in formulas["E60"].value
    assert cached["G60"].value == pytest.approx(0.05)


def test_no_points_are_not_exported_as_zero_totals():
    project = evaluated_project()
    for review in project.matrix.scores:
        review.points = None
    sheet = read(evaluation_workbook(project))["06_Evaluation"]
    assert all(sheet[f"{c}58"].value is None for c in "EGI")
    assert all(sheet[f"{c}60"].value is None for c in "EGI")
    assert "0.0%" in sheet["E4"].value


def test_open_must_checks_keep_points_and_provisional_malus():
    project = evaluated_project()
    project.matrix.mandatory_reviews.clear()
    book = read(evaluation_workbook(project))
    # Not analysed yet: the supplier stays eligible, the gate itself is open.
    assert book["01_General_Data"]["K15"].value == 1
    assert book["01_General_Data"]["K17"].value == "Offen"
    sheet = book["06_Evaluation"]
    assert "Vorläufig" in sheet["E4"].value
    assert sheet["E58"].value == 1000
    assert sheet["I60"].value == pytest.approx(0.05)


def test_score_warnings_are_exported_alongside_numeric_points():
    project = evaluated_project()
    project.matrix.scores[0].warnings = ["Servicefrist muss geklärt werden."]
    sheet = read(evaluation_workbook(project))["06_Evaluation"]
    assert sheet["E8"].value == 10
    assert "Servicefrist muss geklärt werden." in sheet["F8"].value
    # A note on a score is information, not a reason to keep the result provisional.
    assert "Vorläufig" not in sheet["E4"].value


def test_excel_and_kriterienmatrix_share_the_same_reason_text():
    # scoreExplanation.test.tsx checks the app against this same file.
    root = Path(__file__).resolve().parents[4]
    fixture = root / "frontend/src/features/decision/scoreExplanations.fixture.json"
    cases = json.loads(fixture.read_text(encoding="utf-8"))
    project = evaluated_project(supplier_count=len(cases))
    first = project.matrix.criteria[0].id
    scores = [s for s in project.matrix.scores if s.criterion_id == first]
    for score, case in zip(scores, cases, strict=True):
        for field, value in case["score"].items():
            setattr(score, field, value)
    sheet = read(evaluation_workbook(project))["06_Evaluation"]
    for column, case in zip(("F", "H", "J"), cases, strict=True):
        assert sheet[f"{column}8"].value == case["text"]


def test_analysis_must_results_fill_the_template_without_a_manual_release():
    from app.domain.models import Result

    project = evaluated_project()
    project.matrix.mandatory_reviews.clear()
    gate = next(m for m in project.matrix.mandatory if m.active)
    statuses = ("fulfilled", "not_fulfilled", "not_evidenced")
    project.results = [
        Result(
            requirement_id="mandatory:" + gate.id,
            supplier_id=supplier.id,
            status=status,
            rationale="Analyse",
            evidence=[],
            mode="copilot",
            model="test",
        )
        for supplier, status in zip(project.suppliers, statuses, strict=True)
    ]
    book = read(evaluation_workbook(project))
    general = book["01_General_Data"]
    assert [general[f"{c}17"].value for c in "KLM"] == [1, "X", "k. A."]
    assert general["L15"].value == "Hinweis"
    assert "Muss-Hinweis" in book["06_Evaluation"]["G4"].value


@pytest.mark.parametrize("points", [0, 10])
def test_ties_and_zero_scores_have_zero_malus(points):
    project = evaluated_project()
    for review in project.matrix.scores:
        review.points = points
    sheet = read(evaluation_workbook(project))["06_Evaluation"]
    assert all(sheet[f"{c}60"].value == 0 for c in "EGI")
    assert all(sheet[f"{c}59"].value == 0 for c in "EGI")


def test_excluded_supplier_does_not_set_comparison_best_or_worst():
    project = evaluated_project()
    project.matrix.mandatory_reviews[0].status = "not_fulfilled"
    book = read(evaluation_workbook(project))
    sheet = book["06_Evaluation"]
    assert "Ausgeschlossen" in sheet["E4"].value
    assert sheet["E60"].value is None
    assert sheet["G60"].value == 0 and sheet["I60"].value == pytest.approx(0.05)
    assert book["01_General_Data"]["K15"].value == "X"


def test_near_ties_use_the_same_tolerance_in_cached_malus_and_excel_formula():
    project = evaluated_project(supplier_count=2)
    for review in project.matrix.scores:
        review.points = 10 if review.supplier_id == "s0" else 10 - 1e-10
    data = evaluation_workbook(project)
    assert read(data)["06_Evaluation"]["G60"].value == 0
    assert "1E-9*MAX" in read(data, formulas=True)["06_Evaluation"]["G60"].value


def test_every_standard_profile_fits_and_uses_its_current_criteria():
    for profile in bundled_template().profiles:
        project = evaluated_project(profile.id, 1)
        book = read(evaluation_workbook(project))
        for group, header in zip(GROUPS, HEADERS):
            expected = [
                c.title for c in project.matrix.criteria if c.active and c.group_id == group
            ]
            actual = [
                book["06_Evaluation"][f"C{header + 2 + offset}"].value
                for offset in range(len(expected))
            ]
            assert actual == expected


def test_no_silent_truncation_when_original_template_capacity_is_exceeded():
    project = evaluated_project()
    original = project.matrix.criteria[0]
    project.matrix.criteria.extend(
        original.model_copy(update={"id": f"extra-{i}"}) for i in range(11)
    )
    with pytest.raises(ValueError, match="zehn Kriterien"):
        evaluation_workbook(project)


def test_default_download_returns_original_layout_and_report_remains_available(client):
    project = evaluated_project()
    client.app.state.store.save(project)
    response = client.get(f"/api/projects/{project.id}/export")
    assert response.status_code == 200, response.text
    assert "Evaluationsmatrix.xlsx" in response.headers["Content-Disposition"]
    assert read(response.content).sheetnames == list(REQUIRED_SHEETS)
    report = client.get(f"/api/projects/{project.id}/report")
    assert report.status_code == 200
    assert "Kriterien und Beiträge" in read(report.content).sheetnames


def test_report_names_long_criterion_texts_once_and_skips_restated_conditions():
    from app.adapters.outbound.reporting.exports import export_workbook
    from app.adapters.outbound.reporting.matrix_export import repeats_result
    from app.domain.evidence_models import ConditionResult
    from app.domain.models import Result
    from app.domain.scoring_defaults import DEFAULT_RUBRIC_VERSION, DEFAULT_SCORING_RUBRIC

    project = evaluated_project()
    report = read(export_workbook(project))
    rows = list(report["Kriterien und Beiträge"].iter_rows(min_row=2, values_only=True))
    first, second = rows[0], rows[1]
    assert first[2] == second[2] and first[7] != second[7]
    assert first[6] == f"Standardregel {DEFAULT_RUBRIC_VERSION}" and not second[6]
    versions = [r for r in report["Versionen und offene Punkte"].iter_rows(values_only=True)]
    assert any(r[0] == "Standardregel" and r[2] == DEFAULT_SCORING_RUBRIC for r in versions)
    project.run.scoring_model, project.run.scoring_reasoning_effort = "points-model", "high"
    versions = read(export_workbook(project))["Versionen und offene Punkte"]
    assert ("Modell für die Punktevergabe", "points-model", "high") in [
        row[:3] for row in versions.iter_rows(values_only=True)
    ]

    shared = {"status": "fulfilled", "rationale": "Belegt.", "evidence": []}
    whole = ConditionResult(condition_id="r1:whole", complete=True, **shared)
    result = Result(
        requirement_id="r1",
        supplier_id="s0",
        mode="copilot",
        model="m",
        condition_results=[whole],
        **shared,
    )
    assert repeats_result(result, whole)
    different = whole.model_copy(update={"rationale": "Abweichende Teilbegründung."})
    assert not repeats_result(
        result.model_copy(update={"condition_results": [different]}), different
    )
