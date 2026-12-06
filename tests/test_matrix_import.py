import hashlib
from io import BytesIO

import pytest
from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from app.adapters.outbound.documents.matrix_import import create_configuration, import_matrix

COUNTS = [
    (4, 3, 5, 8),
    (4, 3, 5, 8),
    (4, 3, 5, 8),
    (8, 8, 4, 8),
    (5, 5, 3, 8),
    (6, 5, 3, 8),
    (5, 3, 4, 8),
    (7, 5, 4, 8),
    (4, 5, 5, 8),
    (4, 3, 5, 1),
    (6, 5, 3, 1),
    (5, 3, 4, 1),
    (5, 5, 3, 1),
]
SHEETS = [
    "02_Criterion_Quality",
    "03_Criterion_Performance",
    "04_Criterion_Service",
    "05_Criterion_Supplier",
]


def matrix_bytes(selected=1, change=None):
    """Synthetic contract fixture; contains no private supplier or company data."""
    book = Workbook()
    book.active.title = "01_General_Data"
    for name in [
        "ExplanationCriteria",
        *SHEETS,
        "06_Evaluation",
    ]:
        book.create_sheet(name)
    general = book["01_General_Data"]
    general["B52"] = selected
    book["06_Evaluation"]["D61"] = 0.05
    for row in range(17, 22):
        general[f"B{row}"] = f"Mandatory {row - 16}"
    for cell, number in {"O27": 3, "P27": 3, "Q27": 3, "P28": 3, "Q28": 3, "Q29": 1}.items():
        general[cell] = number
    for index, counts in enumerate(COUNTS, 1):
        general[f"B{38 + index}"] = f"Profile {index}"
        column = 4 + 3 * (index - 1)
        for group_index, (first, count) in enumerate(zip((4, 15, 26, 37), counts), 1):
            for slot in range(10):
                row = first + slot
                exp = book["ExplanationCriteria"]
                exp[f"C{row}"] = f"{group_index}.{slot + 1}"
                if slot < count:
                    exp.cell(row, column, f"P{index} criterion {group_index}.{slot + 1}")
                    exp.cell(row, column + 1, f"Definition P{index} row {row}")
                    exp.cell(row, column + 2, "Illustrative example only")
    for sheet, first in zip(SHEETS, (4, 15, 26, 37)):
        target = book[sheet]
        for slot in range(10):
            row = 5 + slot
            nested = '""'
            for index in range(13, 0, -1):
                col = get_column_letter(4 + 3 * (index - 1))
                nested = (
                    f"IF('01_General_Data'!$B$52={index},"
                    f"ExplanationCriteria!{col}{first + slot},{nested})"
                )
            target[f"D{row}"] = "=" + nested
            target[f"E{row}"] = f"=D{row}"
            for other in range(slot + 1, 10):
                target.cell(row, 7 + other, 1)
            target[f"R{row}"] = f"=Q{row}/Q15"
    if change:
        change(book)
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def test_all_profiles_and_selected_project_weights_without_formula_caches():
    data = matrix_bytes()
    template = import_matrix("matrix.xlsm", data)
    assert template.sha256 == hashlib.sha256(data).hexdigest()
    assert [len(p.criteria) for p in template.profiles] == [sum(c) for c in COUNTS]
    assert len(template.mandatory) == 5
    assert len(template.current_criteria) == 20
    assert template.initial_weights.main == pytest.approx(
        {"quality": 0.375, "performance": 7 / 24, "service": 3 / 24, "supplier": 5 / 24}
    )
    # Equal row positions across profiles must not reuse a semantic ID or title.
    assert template.profiles[0].criteria[0].id != template.profiles[1].criteria[0].id
    assert template.current_criteria[0].source[-2].formula == "=D5"
    assert template.current_criteria[0].source[-2].cached_value is None


def test_seven_sheet_matrix_keeps_evaluation_malus():
    template = import_matrix("reduced.xlsx", matrix_bytes())
    assert create_configuration(template).max_malus == 0.05
    assert all("TCO" not in w and "Risikoanalyse" not in w for w in template.warnings)


@pytest.mark.parametrize(
    "sheet", ["01_General_Data", "ExplanationCriteria", *SHEETS, "06_Evaluation"]
)
def test_each_remaining_source_sheet_is_required(sheet):
    with pytest.raises(ValueError, match="CGP-Matrixvorlage"):
        import_matrix("incomplete.xlsx", matrix_bytes(change=lambda book: book.remove(book[sheet])))


def test_project_overrides_explanations_deactivation_and_new_slot_survive():
    def change(book):
        sheet = book[SHEETS[0]]
        sheet["E5"] = "Custom title"
        sheet["F5"] = "Custom measurable definition"
        sheet["E6"] = "Changed with no new definition"
        sheet["E7"] = None
        sheet["E14"] = "Additional tenth slot"
        sheet["F14"] = "Custom additional explanation"

    template = import_matrix("matrix.xlsx", matrix_bytes(change=change))
    criteria = {c.position: c for c in template.current_criteria}
    assert criteria["1.1"].title == "Custom title"
    assert criteria["1.1"].explanation == "Custom measurable definition"
    assert criteria["1.2"].explanation == ""
    assert criteria["1.3"].active is False
    assert criteria["1.10"].active is True
    assert any("geänderter Titel" in w for w in template.warnings)
    config = create_configuration(template)
    assert config.criteria[0].title == "Custom title"
    assert config.template.profiles[0].criteria[0].title != "Custom title"


@pytest.mark.parametrize("selection", range(1, 14))
def test_selected_profile_configuration_and_fixed_weight_variants(selection):
    template = import_matrix("matrix.xlsx", matrix_bytes(selected=selection))
    config = create_configuration(template)
    assert len(config.criteria) == sum(COUNTS[selection - 1])
    fixed = config.scenarios[0].rules.fixed_main
    assert bool(fixed) is (selection in (6, 7))
    assert sum(config.scenarios[0].main.values()) == pytest.approx(1)
    if selection >= 10:
        supplier = [c for c in config.criteria if c.group_id == "supplier"]
        assert len(supplier) == 1
        assert config.scenarios[0].sub[supplier[0].id] == 1


def test_new_profile_does_not_inherit_old_row_pairwise_judgments():
    template = import_matrix("matrix.xlsx", matrix_bytes())
    config = create_configuration(template, "cgp-04")
    assert config.scenarios[0].mode == "direct"
    assert not config.scenarios[0].pairwise_sub
    assert config.scenarios[0].sub["cgp-04:1.1"] == pytest.approx(1 / 8)
    assert not config.scores and not config.mandatory_reviews


def test_known_selector_typo_is_preserved_as_warning_not_silently_corrected():
    def change(book):
        cell = book[SHEETS[2]]["D6"]
        cell.value = cell.value.replace(
            "=12,ExplanationCriteria!AK27", "=12,ExplanationCriteria!AH27"
        )

    template = import_matrix("matrix.xlsm", matrix_bytes(selected=12, change=change))
    criterion = next(c for c in template.current_criteria if c.position == "3.2")
    assert criterion.title.startswith("P11 ")
    assert criterion.explanation == ""
    assert any("AH27 statt AK27" in w for w in template.warnings)


def test_unrecognized_formula_and_invalid_contract_are_rejected():
    def change(book):
        book[SHEETS[0]]["E5"] = '=WEBSERVICE("https://example.invalid")'

    with pytest.raises(ValueError, match="Unbekannte Projektformel"):
        import_matrix("matrix.xlsx", matrix_bytes(change=change))
    with pytest.raises(ValueError, match="Index"):
        import_matrix("matrix.xlsx", matrix_bytes(selected=14))
    with pytest.raises(ValueError, match="lesbare"):
        import_matrix("broken.xlsm", b"not a zip archive")


def test_raw_numeric_project_weights_override_formulas_without_hidden_constraints():
    def change(book):
        main = book["01_General_Data"]
        for row, number in zip(range(27, 31), (0.6, 0.2, 0.1, 0.1)):
            main[f"R{row}"] = number
        for cell in ("O27", "P27", "Q27", "P28", "Q28", "Q29"):
            main[cell] = None  # unused, since all main values are explicitly given
        quality = book[SHEETS[0]]
        for row, number in zip(range(5, 9), (0, 0.2, 0.3, 0.5)):
            quality[f"R{row}"] = number
            for column in range(8, 17):
                quality.cell(row, column).value = None

    template = import_matrix("matrix.xlsx", matrix_bytes(change=change))
    assert template.initial_weights.mode == "direct"
    assert template.initial_weights.main["quality"] == 0.6
    assert template.initial_weights.main["supplier"] == 0.1
    assert template.initial_weights.rules.supplier_min == 0
    assert template.initial_weights.sub["cgp-01:1.1"] == 0
    assert template.initial_weights.sub["cgp-01:1.4"] == 0.5
    assert create_configuration(template, "cgp-04").scenarios[0].main["supplier"] == 0.1


def test_mixed_numeric_and_formula_weights_are_validated_without_renormalizing():
    def change(book):
        book["01_General_Data"]["R27"] = 0.6

    with pytest.raises(ValueError, match="100 %"):
        import_matrix("matrix.xlsx", matrix_bytes(change=change))


def test_invalid_raw_weight_and_incomplete_direct_weights_are_rejected():
    def percent_text(book):
        book["01_General_Data"]["R27"] = "37.5 %"

    with pytest.raises(ValueError, match="Direktgewicht"):
        import_matrix("matrix.xlsx", matrix_bytes(change=percent_text))

    def missing_comparison(book):
        book["01_General_Data"]["R27"] = 0.375
        book["01_General_Data"]["O27"] = None

    with pytest.raises(ValueError, match="Hauptvergleich"):
        import_matrix("matrix.xlsx", matrix_bytes(change=missing_comparison))
