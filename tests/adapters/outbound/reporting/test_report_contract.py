import io
import zipfile

import pytest
from openpyxl import load_workbook

from app.adapters.outbound.reporting.exports import export_workbook
from app.adapters.outbound.reporting.report_contract import (
    REPORT_SHA256,
    REPORT_VERSION,
    TABLES,
    validate_contract,
)
from app.application.workflow.demo import create_demo
from app.domain.model_policy import resolve_budgets
from tests.adapters.inbound.api.test_matrix_api import import_project


def test_report_tables_provenance_and_deterministic_archive(client):
    data = import_project(client)
    project = client.app.state.store.get(data["id"])
    for key, value in resolve_budgets(
        {"context_tokens": 328000, "max_output_tokens": 128000}
    ).items():
        setattr(project.run, key, value)
    first = export_workbook(project)
    assert first == export_workbook(project)
    book = load_workbook(io.BytesIO(first))
    validate_contract(book, matrix=True)
    assert "Kosten und Risiko" not in book.sheetnames
    assert [c.value for c in book["Entscheidung"][1]] == [
        "Lieferant",
        "Zulässigkeit",
        "Punkte (max. 1000)",
        "Malus (Anteil)",
        "Technischer Rang",
        "Vollständig bewertet",
        "Hinweise",
        "Bewerteter Gewichtsanteil",
        "Punkte auf gemeinsamer Vergleichsbasis",
        "Gemeinsamer Gewichtsanteil",
        "Vorläufig",
    ]
    assert all(name in book[sheet].tables for sheet, name, _, _ in TABLES)
    assert any(
        r[0].value == "Berichtsvertrag"
        and r[1].value == REPORT_VERSION
        and r[2].value == REPORT_SHA256
        for r in book["Versionen und offene Punkte"]
    )
    assert any(
        row[0].value == "Antworttoken angefordert / wirksam"
        and row[1].value == "Providermaximum"
        and row[2].value == 128000
        for row in book["Versionen und offene Punkte"]
    )
    with zipfile.ZipFile(io.BytesIO(first)) as archive:
        assert not any("vbaProject" in n or "externalLink" in n for n in archive.namelist())


@pytest.mark.parametrize(
    "name", ['=HYPERLINK("https://evil.example")', "+1+1", "-3", "@SUM(A1)", "\t=1+1"]
)
def test_supplier_headers_are_literal_and_no_formulas_are_exported(name):
    project = create_demo()
    project.suppliers[0].name = name
    book = load_workbook(io.BytesIO(export_workbook(project)))
    assert book["Vergleichsmatrix"]["D1"].data_type == "s"
    assert book["Vergleichsmatrix"]["D1"].value == "'" + name
    validate_contract(book, matrix=False)


def test_visible_long_text_segments_reconstruct_source_without_truncation():
    project = create_demo()
    original = "技术😀 Zeile vollständig.\n" * 2000
    project.requirements[0].text = original
    book = load_workbook(io.BytesIO(export_workbook(project)))
    reference = book["Vergleichsmatrix"]["B2"].value
    identifier = reference.rsplit(" / ", 1)[-1]
    values = [
        r[2].value for r in book["Langtexte"].iter_rows(min_row=2) if r[0].value == identifier
    ]
    assert "".join(values) == original
    assert all(len(v) <= 1000 for v in values)
    assert book["Langtexte"].print_title_rows == "$1:$1"


def test_contract_rejects_missing_table_changed_columns_and_external_formula():
    book = load_workbook(io.BytesIO(export_workbook(create_demo())))
    book["Warnungen"]["B2"] = "=1+1"
    with pytest.raises(ValueError, match="Formel"):
        validate_contract(book, matrix=False)

    book["Warnungen"]["B2"] = "literal"
    del book["Warnungen"].tables["tblWarnings"]
    with pytest.raises(ValueError, match="Berichtstabelle"):
        validate_contract(book, matrix=False)


@pytest.mark.parametrize("mutation", ["range", "columns", "macros", "links"])
def test_report_rejects_tampered_layout_and_active_content(mutation):
    book = load_workbook(io.BytesIO(export_workbook(create_demo())))
    if mutation == "range":
        book["Warnungen"].tables["tblWarnings"].ref = "A1:A1"
    elif mutation == "columns":
        book["Warnungen"].tables["tblWarnings"].tableColumns[0].name = "Unexpected"
    elif mutation == "macros":
        book.vba_archive = object()
    else:
        book._external_links = [object()]
    with pytest.raises(ValueError):
        validate_contract(book, matrix=False)
