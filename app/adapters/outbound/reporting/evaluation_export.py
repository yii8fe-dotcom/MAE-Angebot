"""Fill the approved seven-sheet Excel layout without losing its drawings or styles.

The selected profile, weights and professional reviews are a project snapshot.
Point contributions, subtotals, totals and malus remain Excel formulas with caches
calculated by the same decision rules as the application.
"""

import hashlib
import json
import math
import re
import xml.etree.ElementTree as ET
from copy import deepcopy
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from openpyxl.utils import column_index_from_string, get_column_letter

from app.adapters.outbound.documents.documents import clean_cell_text
from app.adapters.outbound.documents.matrix_import import CRITERIA_SHEETS
from app.domain.decision import calculate_decision
from app.domain.matrix_models import GROUPS
from app.infrastructure.paths import resource_root

NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
ET.register_namespace("x", NS)
ET.register_namespace("r", "http://schemas.openxmlformats.org/officeDocument/2006/relationships")
HEADERS = (6, 19, 32, 45)
SUPPLIER_COLUMNS = ("B", "D", "F", "H", "K", "M", "O", "Q")
# Compact cell values in the template's Muss block: 1 = met, X = not met.
ELIGIBILITY_CELLS = {"eligible": 1, "flagged": "Hinweis", "excluded": "X", "unclear": "Offen"}
GATE_CELLS = {
    "fulfilled": 1,
    "not_fulfilled": "X",
    "partial": "teilw.",
    "not_evidenced": "k. A.",
    "contradictory": "?",
}


def tag(name):
    return f"{{{NS}}}{name}"


class Sheet:
    def __init__(self, data):
        self.root = ET.fromstring(data)
        self.data = self.root.find(tag("sheetData"))
        self.rows = {int(row.attrib["r"]): row for row in self.data}
        self.cells = {cell.attrib["r"]: cell for row in self.data for cell in row}

    def set(self, address, value=None, formula=None):
        cell = self.cells.get(address)
        if cell is None:
            raise ValueError(f"Zelle {address} fehlt in der Originalvorlage.")
        for child in list(cell):
            cell.remove(child)
        cell.attrib.pop("t", None)
        if formula:
            ET.SubElement(cell, tag("f")).text = formula
            if value is None:
                cell.set("t", "str")
                ET.SubElement(cell, tag("v"))
                return
        if value is None:
            return
        if isinstance(value, (int, float)):
            if not math.isfinite(value):
                raise ValueError(f"Ungültige Zahl für {address}.")
            ET.SubElement(cell, tag("v")).text = str(value)
        else:
            # Control characters cannot be stored in XML; line-break-like ones stay breaks.
            value = clean_cell_text(str(value))
            if len(value.encode("utf-16-le")) // 2 > 32767:
                raise ValueError(
                    "Ein Text überschreitet die Excel-Zellgrenze. "
                    "Bitte den vollständigen Prüfbericht herunterladen."
                )
            cell.set("t", "str" if formula else "inlineStr")
            if formula:
                ET.SubElement(cell, tag("v")).text = value
            else:
                text = ET.SubElement(ET.SubElement(cell, tag("is")), tag("t"))
                text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                text.text = value

    def snapshot_formulas(self):
        # Freeze template selectors and pairwise helpers before replacing their
        # inputs; they must not recalculate back to the sample project in Excel.
        for address, cell in self.cells.items():
            if cell.find(tag("f")) is None:
                continue
            cached = cell.findtext(tag("v"))
            value = None
            if cached and cell.get("t") != "e":
                value = cached if cell.get("t") == "str" else float(cached)
            self.set(address, value)

    def fit_row(self, row, texts):
        lines = max(
            (
                sum(max(1, math.ceil(len(line) / width)) for line in text.split("\n"))
                for text, width in texts
                if text
            ),
            default=1,
        )
        element = self.rows[row]
        element.set("ht", str(min(409, max(float(element.get("ht", "15")), lines * 12 + 6))))
        element.set("customHeight", "1")

    def supplier_columns(self, count):
        columns = self.root.find(tag("cols"))
        for column in list(columns):
            first, last = int(column.get("min")), int(column.get("max"))
            if last < 5 or first > 20:
                continue
            index = list(columns).index(column)
            columns.remove(column)
            for number in range(first, last + 1):
                copy = deepcopy(column)
                copy.set("min", str(number))
                copy.set("max", str(number))
                if 5 <= number <= 20:
                    if (number - 5) // 2 >= max(3, count):
                        copy.set("hidden", "1")
                    else:
                        copy.attrib.pop("hidden", None)
                columns.insert(index, copy)
                index += 1

    def serialize(self):
        return ET.tostring(self.root, encoding="utf-8", xml_declaration=True)


def _template_parts():
    root = resource_root() / "resources" / "evaluation-template"
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    parts = {}
    for name, entry in manifest["parts"].items():
        content = (root / entry["resource"]).read_bytes()
        if hashlib.sha256(content).hexdigest() != entry["sha256"]:
            raise ValueError("Die gespeicherte Excel-Layoutvorlage ist beschädigt.")
        parts[name] = content
    return parts


def _pairwise(sheet, ids, choices, first_row, first_column, total_column):
    for left_index, left in enumerate(ids):
        total = 0
        complete = True
        for right_index, right in enumerate(ids):
            value = "x" if left == right else choices.get(f"{left}|{right}")
            if value is None and f"{right}|{left}" in choices:
                value = 4 - choices[f"{right}|{left}"]
            if left != right:
                complete &= value is not None
                total += value or 0
            sheet.set(
                f"{get_column_letter(first_column + right_index)}{first_row + left_index}", value
            )
        sheet.set(f"{total_column}{first_row + left_index}", total if complete else None)


def _general(sheet, matrix, scenario, project, summary):
    profile = next(p for p in matrix.template.profiles if p.id == matrix.profile_id)
    sheet.set("B52", profile.index)
    sheet.set("L7", profile.name)
    status = "Vollständig bewertet" if summary.complete else "Vorläufig – Bewertung unvollständig"
    if project.is_demo:
        status = "DEMO / TESTDATEN · " + status
    note = f"{project.name} · {status} · {scenario.name} · Matrixversion {matrix.revision}"
    if not summary.complete:
        note += (
            f" · Gemeinsame Vergleichsbasis: {summary.comparison_coverage:.1%} des Gewichts. "
            "Fehlende Punkte bleiben leer; Teilsummen verteilen keine Gewichte um."
        )
    sheet.set("B32", note)
    sheet.fit_row(32, [(note, 140)])
    gates = [m for m in matrix.mandatory if m.active]
    checks = {(m.supplier_id, m.mandatory_id): m for m in matrix.mandatory_reviews}
    analysed = {(r.supplier_id, r.requirement_id): r.status for r in project.results}
    for address in sheet.cells:
        column, row = re.fullmatch(r"([A-Z]+)(\d+)", address).groups()
        if 15 <= int(row) <= 24 and column_index_from_string(column) >= 21:
            sheet.set(address)
    for index in range(8):
        supplier = project.suppliers[index] if index < len(project.suppliers) else None
        column = get_column_letter(11 + index)
        sheet.set(f"{SUPPLIER_COLUMNS[index]}13", supplier.name if supplier else None)
        sheet.set(f"{SUPPLIER_COLUMNS[index]}14")
        sheet.set(f"{column}16", supplier.name if supplier else None)
        sheet.set(
            f"{column}15",
            ELIGIBILITY_CELLS.get(summary.rows[index].eligibility, "Offen") if supplier else None,
        )
        for offset in range(8):
            gate = gates[offset] if offset < len(gates) else None
            sheet.set(f"B{17 + offset}", gate.title if gate else None)
            review = checks.get((supplier.id, gate.id)) if supplier and gate else None
            value = None
            if supplier and gate:
                # A person's review is authoritative; otherwise the analysis result counts.
                status = (
                    review.status
                    if review and review.confirmed and review.status != "unclear"
                    else analysed.get((supplier.id, f"mandatory:{gate.id}"))
                )
                value = GATE_CELLS.get(status, "Offen")
            sheet.set(f"{column}{17 + offset}", value)
    sheet.fit_row(13, [(s.name, 14) for s in project.suppliers])
    sheet.fit_row(16, [(s.name, 7) for s in project.suppliers])
    for offset, gate in enumerate(gates):
        sheet.fit_row(17 + offset, [(gate.title, 65)])
    for index, group in enumerate(GROUPS):
        sheet.set(f"R{27 + index}", scenario.main[group])
        for column in range(14, 18):
            sheet.set(f"{get_column_letter(column)}{27 + index}")
        sheet.set(f"J{27 + index}")
    sheet.set("J31")
    sheet.set("R31", sum(scenario.main.values()), "SUM(R27:R30)")
    if scenario.mode == "pairwise":
        _pairwise(sheet, GROUPS, scenario.pairwise_main, 27, 14, "J")
    else:
        sheet.set(
            "B26",
            "Direkte Gewichtung für diesen Vergleich; maßgeblich sind die Anteile in Spalte R.",
        )


def _criteria(sheet, group_index, members, scenario):
    sheet.set("R2", scenario.main[GROUPS[group_index]], f"'01_General_Data'!R{27 + group_index}")
    for offset in range(10):
        row = 5 + offset
        criterion = members[offset] if offset < len(members) else None
        sheet.set(f"D{row}", criterion.title if criterion else None)
        sheet.set(f"E{row}", criterion.title if criterion else None)
        sheet.set(f"F{row}", criterion.explanation if criterion else None)
        sheet.set(f"R{row}", scenario.sub[criterion.id] if criterion else None)
        sheet.set(f"Q{row}")
        sheet.set(f"{get_column_letter(7 + offset)}3", criterion.title if criterion else None)
        for column in range(7, 17):
            sheet.set(f"{get_column_letter(column)}{row}")
        if criterion:
            sheet.fit_row(row, [(criterion.title, 25), (criterion.explanation, 30)])
    sheet.set("Q15")
    sheet.set("R15", sum(scenario.sub[c.id] for c in members), "SUM(R5:R14)")
    if scenario.mode == "pairwise":
        _pairwise(
            sheet,
            [c.id for c in members],
            scenario.pairwise_sub.get(GROUPS[group_index], {}),
            5,
            7,
            "Q",
        )
        sheet.fit_row(3, [(c.title, 8) for c in members])


def _evaluation(sheet, matrix, scenario, project, summary, groups):
    reviews = {(s.supplier_id, s.criterion_id): s for s in matrix.scores}
    sheet.supplier_columns(len(project.suppliers))
    sheet.set("D61", matrix.max_malus)
    sheet.set(
        "E2",
        "DEMO / TESTDATEN"
        if project.is_demo
        else "Alternatives evaluated"
        if summary.complete
        else "Vorläufig – Bewertung unvollständig",
    )
    if not summary.complete:
        sheet.set("C58", "Punkte / Teilsumme")
        sheet.set("C59", "Relativer Abstand (gemeinsame Basis, vorläufig)")
        sheet.set("C60", "Technischer Malus (gemeinsame Basis, vorläufig)")
    headers = []
    for supplier_index in range(8):
        column = get_column_letter(5 + 2 * supplier_index)
        reason_column = get_column_letter(6 + 2 * supplier_index)
        helper = get_column_letter(22 + supplier_index)
        supplier = (
            project.suppliers[supplier_index] if supplier_index < len(project.suppliers) else None
        )
        decision = summary.rows[supplier_index] if supplier else None
        header = supplier.name if supplier else None
        if decision and decision.eligibility == "excluded":
            header += "\nAusgeschlossen (Muss-Prüfung)"
        elif decision and decision.eligibility == "flagged":
            header += "\nMuss-Hinweis: laut Angebot nicht erfüllt"
        if decision and decision.eligibility != "excluded" and decision.provisional:
            header += f"\nVorläufig · bewertet: {decision.scoring_coverage:.1%} des Gewichts"
            if decision.rank is not None:
                header += (
                    f"\nRang {decision.rank} · gemeinsame Basis: {decision.ranking_score:.2f} "
                    f"Punkte bei {summary.comparison_coverage:.1%} des Gewichts"
                )
            else:
                header += "\nGemeinsame Rangfolge noch offen"
        headers.append(header or "")
        sheet.set(f"{column}4", header)
        contributions = {c.criterion_id: c for c in decision.contributions} if decision else {}
        subtotals = []
        scored_counts = []
        comparison_terms = []
        comparison_checks = []
        for group_index, group in enumerate(GROUPS):
            members = groups[group]
            heading = HEADERS[group_index]
            start, end, subtotal = heading + 2, heading + 11, heading + 12
            subtotals.append(f"{column}{subtotal}")
            sheet.set(f"D{heading}", scenario.main[group], f"'01_General_Data'!R{27 + group_index}")
            group_values = [contributions[c.id] for c in members] if supplier else []
            group_score = None
            scored = [c for c in group_values if c.points is not None and c.weight > 0]
            if supplier and (scored or scenario.main[group] == 0):
                group_score = sum(c.contribution for c in scored)
            for offset in range(10):
                row = start + offset
                criterion = members[offset] if offset < len(members) else None
                sheet.set(f"B{row}", criterion.position if criterion else None)
                sheet.set(f"C{row}", criterion.title if criterion else None)
                sheet.set(f"D{row}", criterion.explanation if criterion else None)
                sheet.set(
                    f"U{row}",
                    scenario.sub[criterion.id] if criterion else None,
                    f"'{CRITERIA_SHEETS[group_index]}'!R{5 + offset}" if criterion else None,
                )
                review = (
                    reviews.get((supplier.id, criterion.id)) if supplier and criterion else None
                )
                points = review.points if review else None
                reason = review.rationale if review else ""
                if review:
                    reason = "\n".join([reason, *getattr(review, "warnings", [])]).strip()
                sheet.set(f"{column}{row}", points)
                sheet.set(f"{reason_column}{row}", reason or None)
                if criterion and criterion.id in summary.comparison_criterion_ids:
                    comparison_terms.append(f"{column}{row}*$U{row}*$D{heading}*100")
                    comparison_checks.append(f"NOT(ISNUMBER({column}{row}))")
                preweighted = (
                    points * scenario.sub[criterion.id] * 100 if points is not None else None
                )
                sheet.set(
                    f"{helper}{row}",
                    preweighted,
                    f'IF({column}{row}="","",$U{row}*{column}{row}*100)'
                    if supplier and criterion
                    else None,
                )
            sheet.set(
                f"U{subtotal}", sum(scenario.sub[c.id] for c in members), f"SUM(U{start}:U{end})"
            )
            sheet.set(
                f"{helper}{subtotal}",
                sum((c.points or 0) * scenario.sub[c.criterion_id] * 100 for c in group_values)
                if supplier
                else None,
                f"SUM({helper}{start}:{helper}{end})" if supplier else None,
            )
            count = (
                f"SUMPRODUCT(--ISNUMBER({column}{start}:{column}{end}),--($U${start}:$U${end}>0))"
            )
            scored_counts.append(f"{count}*$D${heading}")
            formula = (
                f'IF($D${heading}=0,0,IF({count}=0,"",'
                f"SUM({helper}{start}:{helper}{end})*$D${heading}))"
            )
            sheet.set(f"{column}{subtotal}", group_score, formula if supplier else None)
        refs = ",".join(subtotals)
        sheet.set(
            f"{column}58",
            decision.score if decision else None,
            f'IF(SUM({",".join(scored_counts)})=0,"",SUM({refs}))' if supplier else None,
        )
        sheet.set(
            f"{helper}58",
            decision.ranking_score if decision else None,
            f'IF(OR({",".join(comparison_checks)}),"",SUM({",".join(comparison_terms)}))'
            if decision and decision.ranking_score is not None
            else None,
        )
        ranked = [
            get_column_letter(22 + i)
            for i, d in enumerate(summary.rows)
            if d.ranking_score is not None
        ]
        refs = ",".join(f"${c}$58" for c in ranked)
        if decision and decision.ranking_score is not None:
            best = max(d.ranking_score for d in summary.rows if d.ranking_score is not None)
            disadvantage = 0 if best == 0 else decision.ranking_score / best - 1
            sheet.set(
                f"{column}59",
                disadvantage,
                f'IF(COUNT({refs})<{len(ranked)},"",IF(MAX({refs})=0,0,{helper}58/MAX({refs})-1))',
            )
            sheet.set(
                f"{column}60",
                decision.malus,
                f'IF(COUNT({refs})<{len(ranked)},"",'
                f"IF(MAX({refs})-MIN({refs})<=MAX(1E-10,1E-9*MAX({refs})),0,"
                f"(MAX({refs})-{helper}58)/(MAX({refs})-MIN({refs}))*$D$61))",
            )
        else:
            sheet.set(f"{column}59")
            sheet.set(f"{column}60")
    sheet.fit_row(4, [(header, 42) for header in headers])
    for group_index, group in enumerate(GROUPS):
        for offset, criterion in enumerate(groups[group]):
            texts = [(criterion.title, 25), (criterion.explanation, 25)]
            for supplier in project.suppliers:
                review = reviews.get((supplier.id, criterion.id))
                texts.append(
                    (
                        (review.rationale if review else "")
                        + ("\n" + "\n".join(getattr(review, "warnings", [])) if review else ""),
                        38,
                    )
                )
            sheet.fit_row(HEADERS[group_index] + 2 + offset, texts)


def evaluation_workbook(project):
    matrix = project.matrix
    if matrix is None:
        raise ValueError("Das Projekt hat keine Evaluationsmatrix.")
    groups = {
        group: [c for c in matrix.criteria if c.active and c.group_id == group] for group in GROUPS
    }
    if (
        len(project.suppliers) > 8
        or any(len(c) > 10 for c in groups.values())
        or len([m for m in matrix.mandatory if m.active]) > 8
    ):
        raise ValueError(
            "Die Originalvorlage bietet Platz für acht Lieferanten, zehn Kriterien je Gruppe und acht Muss-Prüfungen. Für größere Vergleiche bitte den vollständigen Prüfbericht herunterladen."
        )
    summary = calculate_decision(
        matrix,
        project.suppliers,
        project.results,
        project.requirements,
        processing_issues=tuple(project.analysis.processing_issues.values()),
        scores_outdated=project.analysis.scores_outdated,
    )
    scenario = next(s for s in matrix.scenarios if s.id == matrix.active_scenario_id)
    parts = _template_parts()
    for index in (1, 3, 4, 5, 6, 7):
        name = f"xl/worksheets/sheet{index}.xml"
        sheet = Sheet(parts[name])
        sheet.snapshot_formulas()
        if index == 1:
            _general(sheet, matrix, scenario, project, summary)
        elif index == 7:
            _evaluation(sheet, matrix, scenario, project, summary, groups)
        else:
            group_index = index - 3
            _criteria(sheet, group_index, groups[GROUPS[group_index]], scenario)
        parts[name] = sheet.serialize()
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for name, data in sorted(parts.items()):
            info = ZipInfo(name, (2024, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            archive.writestr(info, data)
    return output.getvalue()
