"""Versioned report layout contract, separate from the imported CGP source matrix.

The existing variable-column comparison sheet remains compatible. Normalized audit
tables below have stable names/columns; application code is their only writer.
No binary template is required for the local renderer or Windows package.
"""

from openpyxl.styles import Alignment, Font
from openpyxl.worksheet.table import Table, TableStyleInfo

from app.application.analysis.retrieval import fingerprint

REPORT_VERSION = "mae-report-v5"
# (sheet, stable Excel table, exact ordered headers, matrix-only)
TABLES = (
    (
        "Verarbeitungslücken",
        "tblProcessingIssues",
        (
            "ID",
            "Phase",
            "Arbeitseinheit",
            "Status",
            "Dokument",
            "Anforderung",
            "Lieferant",
            "Kriterium",
            "Grund",
            "Versuche",
            "Auftrag",
            "Abhängigkeiten",
            "Prüfhinweise",
        ),
        False,
    ),
    (
        "Auftragsbudgets",
        "tblJobBudgets",
        (
            "Auftrag",
            "Typ",
            "Modell",
            "Reasoning",
            "Kontextstufe",
            "Status",
            "Versuche",
            "Eingabegrenze",
            "Antwortgrenze",
            "Eingabeschätzung",
            "Ausgabeschätzung",
            "Gemessene Eingabe",
            "Gemessene Antwort",
            "Laufzeit Sekunden",
        ),
        False,
    ),
    (
        "Entscheidung",
        "tblDecision",
        (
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
        ),
        True,
    ),
    (
        "Kriterienstamm",
        "tblCriteria",
        (
            "Kriterium-ID",
            "Profil",
            "Gruppe",
            "Titel",
            "Erklärung",
            "Bewertungsregel",
            "Aktiv",
            "Muss",
        ),
        True,
    ),
    (
        "Kriterien und Beiträge",
        "tblContributions",
        (
            "Profil",
            "Gruppe",
            "Kriterium-ID",
            "Titel",
            "Erklärung",
            "Beispiel (keine Evidenz)",
            "Bewertungsregel",
            "Lieferant",
            "Hauptgewicht",
            "Untergewicht",
            "Effektives Gewicht",
            "Einzelbefunde",
            "Punkte",
            "Gewichteter Beitrag",
            "Punkte bestätigt",
            "Punktebegründung",
            "Excel-Quellen",
        ),
        True,
    ),
    (
        "Referenzanforderungen",
        "tblRequirements",
        (
            "ID",
            "Titel",
            "Anforderung",
            "Bedingungen",
            "Priorität",
            "Kriterienzuordnungen",
            "Originalquelle",
            "Referenzbelege",
        ),
        False,
    ),
    (
        "Bewertungen und Belege",
        "tblAssessments",
        (
            "Anforderungs-ID",
            "Lieferant",
            "Bewertung",
            "Begründung",
            "Quellen und wörtliche Belege",
            "Klärungsbedarf",
            "Modus",
            "Modell",
            "Prompt-Version",
            "Zeitpunkt",
        ),
        False,
    ),
    (
        "Einzelne Quellenbelege",
        "tblEvidence",
        (
            "Anforderung",
            "Lieferant",
            "Dokument-ID",
            "Dokument",
            "Revision",
            "Abschnitt",
            "Wörtlicher Beleg",
            "Prüfende Person",
            "Geprüft am",
        ),
        False,
    ),
    (
        "Muss-Prüfungen",
        "tblMandatory",
        ("Lieferant", "Muss-ID", "Titel", "Status", "Bestätigt", "Begründung"),
        True,
    ),
    (
        "Bearbeitungsabdeckung",
        "tblCoverage",
        (
            "Dokument",
            "Abschnitt",
            "Fragment",
            "Von (Zeichen)",
            "Bis (exklusiv)",
            "Phase",
            "Anforderung",
            "Lieferant",
            "Vollständig verarbeitet",
            "Auftrag",
        ),
        False,
    ),
    ("Warnungen", "tblWarnings", ("Art", "Hinweis"), False),
    ("Versionen und offene Punkte", "tblVersions", ("Art", "Kennung", "Wert / Hinweis"), False),
    (
        "Kriterienzuordnungen",
        "tblMappings",
        (
            "Anforderung",
            "Kriterium",
            "Begründung",
            "Auftrag",
            "Kriterien-Fingerprint",
            "Modell",
            "Prompt-Version",
        ),
        False,
    ),
    (
        "Teilbedingungen",
        "tblConditions",
        (
            "Anforderung",
            "Lieferant",
            "Bedingung",
            "Originaltext",
            "Status",
            "Begründung",
            "Belege",
            "Klärungsbedarf",
        ),
        False,
    ),
)
REPORT_SHA256 = fingerprint([REPORT_VERSION, TABLES])


def apply_contract(book, *, matrix):
    for sheet, name, columns, matrix_only in TABLES:
        if matrix_only and not matrix:
            continue
        if sheet not in book.sheetnames:
            raise ValueError(f"Das Berichtsblatt {sheet} fehlt.")
        target = book[sheet]
        if tuple(c.value for c in target[1]) != columns:
            raise ValueError(f"Das Berichtsblatt {sheet} enthält unerwartete Spalten.")
        # Excel repairs a workbook whose sheet-level AutoFilter overlaps a table; the
        # table carries its own header filter.
        target.auto_filter.ref = None
        if target.max_row < 2:
            # Excel also rejects a table without any data row. Keep the stable table
            # contract with one empty data row instead.
            target.append([None] * len(columns))
            for cell in target[2]:
                cell.font = Font(size=11, color="243447")
                cell.alignment = Alignment(vertical="top", wrap_text=True)
        table = Table(displayName=name, ref=target.dimensions)
        table._initialise_columns()
        for column, expected in zip(table.tableColumns, columns, strict=True):
            column.name = expected
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
        target.add_table(table)
    validate_contract(book, matrix=matrix)


def validate_contract(book, *, matrix):
    if book.vba_archive or book._external_links:
        raise ValueError("Der Bericht darf keine Makros oder externen Verknüpfungen enthalten.")
    for sheet in book:
        for row in sheet:
            for cell in row:
                if cell.data_type == "f" or cell.hyperlink:
                    raise ValueError("Unerwartete Formel oder Verknüpfung im statischen Bericht.")

    for sheet, name, columns, matrix_only in TABLES:
        if matrix_only and not matrix:
            continue
        if sheet not in book.sheetnames or name not in book[sheet].tables:
            raise ValueError("Eine erforderliche Berichtstabelle fehlt.")
        if tuple(c.value for c in book[sheet][1]) != columns:
            raise ValueError(
                "Die Spalten der Berichtstabelle stimmen nicht mit der Version überein."
            )
        table = book[sheet].tables[name]
        if (
            table.ref != book[sheet].dimensions
            or tuple(c.name for c in table.tableColumns) != columns
        ):
            raise ValueError("Bereich oder Spaltenvertrag der Berichtstabelle ist verändert.")
