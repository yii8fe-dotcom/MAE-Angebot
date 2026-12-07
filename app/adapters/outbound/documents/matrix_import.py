"""Read the known CGP matrix contract without evaluating formulas or loading VBA."""

import hashlib
import math
import re
import warnings
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from app.domain.decision import (
    calculate_pairwise_weights,
    main_weights_from_pairwise,
    validate_weights,
)
from app.domain.matrix_models import (
    GROUPS,
    CellSource,
    Criterion,
    MandatoryCriterion,
    MaterialProfile,
    MatrixConfiguration,
    MatrixTemplate,
    WeightRules,
    WeightScenario,
)
from app.domain.scoring_defaults import fill_missing_rubrics, normalize_rubric_provenance

CRITERIA_SHEETS = (
    "02_Criterion_Quality",
    "03_Criterion_Performance",
    "04_Criterion_Service",
    "05_Criterion_Supplier",
)
ROW_STARTS = (4, 15, 26, 37)
REQUIRED_SHEETS = (
    "01_General_Data",
    "ExplanationCriteria",
    *CRITERIA_SHEETS,
    "06_Evaluation",
)


def _text(value: object) -> str:
    return "" if value is None or value == 0 else str(value).strip()


def _rules(index: int) -> WeightRules:
    return WeightRules(
        supplier_min=0.2, fixed_main=dict.fromkeys(GROUPS, 0.25) if index in (6, 7) else {}
    )


def _profile_references(formula: str) -> dict[int, str]:
    pattern = r"IF\('01_General_Data'!\$B\$52=(\d+),ExplanationCriteria!([A-Z]+\d+),"
    matches = re.findall(pattern, formula, re.IGNORECASE)
    remainder = re.sub(pattern, "", formula, flags=re.IGNORECASE)
    if remainder != '=""' + ")" * 13 or [int(i) for i, _ in matches] != list(range(1, 14)):
        raise ValueError(
            "Unbekannte Vorlagenformel; nur der bekannte Profilauswahlausdruck ist erlaubt."
        )
    return {int(i): cell.upper() for i, cell in matches}


def import_matrix(filename: str, data: bytes) -> MatrixTemplate:
    if Path(filename).suffix.lower() not in (".xlsm", ".xlsx"):
        raise ValueError("Die Bewertungsmatrix muss eine XLSM- oder XLSX-Datei sein.")
    if len(data) > 30 * 1024 * 1024:
        raise ValueError("Die Bewertungsmatrix überschreitet 30 MB.")
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 10000 or sum(e.file_size for e in entries) > 150 * 1024 * 1024:
                raise ValueError("Die entpackte Bewertungsmatrix ist zu groß.")
            if any(e.file_size > 50 * 1024 * 1024 for e in entries):
                raise ValueError("Ein Bestandteil der Bewertungsmatrix ist zu groß.")
            has_vba = "xl/vbaProject.bin" in archive.namelist()
            external_links = any(e.filename.startswith("xl/externalLinks/") for e in entries)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            raw = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
            cached = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
    except (BadZipFile, OSError, KeyError) as exc:
        raise ValueError("Die Datei ist keine lesbare Excel-Arbeitsmappe.") from exc
    try:
        return _read_contract(filename, data, raw, cached, has_vba, external_links)
    finally:
        raw.close()
        cached.close()


def _read_contract(filename, data, raw, cached, has_vba, external_links) -> MatrixTemplate:
    if any(name not in raw.sheetnames for name in REQUIRED_SHEETS):
        raise ValueError("Die Datei entspricht nicht der unterstützten CGP-Matrixvorlage.")
    # Cache only the bounded contract regions. Repeated read-only cell access reparses XML.
    regions = {
        "01_General_Data": (52, 37),
        "ExplanationCriteria": (46, 42),
        "06_Evaluation": (61, 20),
    } | {s: (15, 18) for s in CRITERIA_SHEETS}
    cells = {}
    cache = {}
    for sheet, (rows, cols) in regions.items():
        cells[sheet] = {
            c.coordinate: c.value
            for row in raw[sheet].iter_rows(max_row=rows, max_col=cols)
            for c in row
            if c.value is not None
        }
        cache[sheet] = {
            c.coordinate: c.value
            for row in cached[sheet].iter_rows(max_row=rows, max_col=cols)
            for c in row
            if c.value is not None
        }

    def value(sheet, cell):
        return cells[sheet].get(cell)

    def source(sheet, cell):
        val = value(sheet, cell)
        formula = val if isinstance(val, str) and val.startswith("=") else None
        return CellSource(
            sheet=sheet,
            cell=cell,
            value=None if formula else val,
            formula=formula,
            cached_value=cache[sheet].get(cell),
        )

    general = "01_General_Data"
    explanation = "ExplanationCriteria"
    selection = value(general, "B52")
    if (
        type(selection) not in (int, float)
        or selection != int(selection)
        or not 1 <= selection <= 13
    ):
        raise ValueError("Das Maschinenprofil in B52 ist kein gültiger Index von 1 bis 13.")
    selection = int(selection)
    notes = [
        "Formeln wurden statisch gelesen; gespeicherte Cachewerte sind keine Neuberechnung.",
        "Relative Punkte 0–10 sind von der Erfüllung des Lastenhefts getrennt zu prüfen.",
        "Supplier-Evaluation-Beispiel 85 hat keine eindeutig definierte Umrechnung auf 0–10.",
        "Vorlagenbeispiele sind keine Lieferantenbelege und keine automatisch gültigen Sollwerte.",
    ]
    if has_vba:
        notes.append(
            "VBA ist vorhanden und wurde nicht ausgeführt; Moduswechsel können Zellen löschen."
        )
    if external_links:
        notes.append("Externe Arbeitsmappenbezüge wurden nicht aufgelöst.")
    profiles = []
    provenance = [source(general, "B52"), source("06_Evaluation", "D61")]
    for index in range(1, 14):
        name = _text(value(general, f"B{38 + index}"))
        if not name or name.startswith("="):
            raise ValueError(f"Profilname {index} fehlt oder ist keine feste Beschriftung.")
        profile_id = f"cgp-{index:02d}"
        column = 4 + 3 * (index - 1)
        criteria = []
        for group_index, (group, first_row) in enumerate(zip(GROUPS, ROW_STARTS), 1):
            for slot in range(10):
                row = first_row + slot
                position = f"{group_index}.{slot + 1}"
                if _text(value(explanation, f"C{row}")) != position:
                    raise ValueError(
                        f"Unerwartete Kriterienposition in ExplanationCriteria!C{row}."
                    )
                addresses = [f"{get_column_letter(column + off)}{row}" for off in range(3)]
                title, definition, example = [_text(value(explanation, a)) for a in addresses]
                if any(v.startswith("=") for v in (title, definition, example)):
                    raise ValueError("Profildefinitionen müssen Text enthalten, keine Formeln.")
                if not title:
                    continue
                criteria.append(
                    Criterion(
                        id=f"{profile_id}:{position}",
                        profile_id=profile_id,
                        position=position,
                        group_id=group,
                        title=title,
                        explanation=definition,
                        example=example,
                        source=[source(explanation, a) for a in addresses],
                    )
                )
        if not criteria:
            raise ValueError(f"Profil {name} enthält keine Kriterien.")
        profiles.append(MaterialProfile(id=profile_id, name=name, index=index, criteria=criteria))
        provenance.append(source(general, f"B{38 + index}"))
    selected = profiles[selection - 1]
    base_by_position = {c.position: c for c in selected.criteria}
    current = []
    for group_index, (group, sheet) in enumerate(zip(GROUPS, CRITERIA_SHEETS), 1):
        for slot in range(10):
            row = 5 + slot
            position = f"{group_index}.{slot + 1}"
            base = base_by_position.get(position)
            entered = value(sheet, f"E{row}")
            linked = isinstance(entered, str) and re.fullmatch(
                rf"=\$?D\$?{row}", entered.strip(), re.IGNORECASE
            )
            if isinstance(entered, str) and entered.startswith("=") and not linked:
                raise ValueError(
                    f"Unbekannte Projektformel {sheet}!E{row}; bitte als Text festlegen."
                )
            if linked:
                hidden = value(sheet, f"D{row}")
                if isinstance(hidden, str) and hidden.startswith("="):
                    references = _profile_references(hidden)
                    for profile_index, address in references.items():
                        expected = (
                            f"{get_column_letter(4 + 3 * (profile_index - 1))}"
                            f"{ROW_STARTS[group_index - 1] + slot}"
                        )
                        if address != expected:
                            notes.append(
                                f"{sheet}!D{row}: Profil {profile_index} verweist auf "
                                f"{address} statt {expected}; Originalbezug erhalten."
                            )
                    selected_address = references[selection]
                    if not re.fullmatch(r"[A-Z]{1,2}(?:[4-9]|[1-3][0-9]|4[0-6])", selected_address):
                        raise ValueError("Profilauswahl verweist außerhalb des Kriterienvertrags.")
                    title = _text(value(explanation, selected_address))
                    if title.startswith("="):
                        raise ValueError("Profilauswahl verweist auf eine weitere Formel.")
                else:
                    title = _text(hidden)
                    notes.append(f"{sheet}!D{row}: Profilauswahl durch festen Zellinhalt ersetzt.")
            else:
                title = _text(entered)
            own_explanation = _text(value(sheet, f"F{row}"))
            if own_explanation.startswith("="):
                raise ValueError(f"Eigene Erklärung {sheet}!F{row} darf keine Formel sein.")
            if not title and not base:
                continue
            unchanged = bool(base and title == base.title)
            definition = own_explanation or (base.explanation if unchanged else "")
            if title and not unchanged and not own_explanation:
                notes.append(
                    f"{position}: geänderter Titel ohne eigene Erklärung; Vorlage nicht übernommen."
                )
            current.append(
                Criterion(
                    id=f"{selected.id}:{position}",
                    profile_id=selected.id,
                    position=position,
                    group_id=group,
                    title=title or base.title,
                    explanation=definition,
                    example=base.example if unchanged else "",
                    active=bool(title),
                    source=(base.source if base else [])
                    + [source(sheet, f"{col}{row}") for col in ("D", "E", "F")],
                )
            )
    scenario = WeightScenario(
        name="Excel-Projektgewichtung", mode="pairwise", rules=_rules(selection)
    )

    def weight_override(sheet, cell):
        entered = value(sheet, cell)
        if entered is None or isinstance(entered, str) and entered.startswith("="):
            return None
        if type(entered) not in (int, float) or not math.isfinite(entered) or not 0 <= entered <= 1:
            raise ValueError(f"Direktgewicht {sheet}!{cell} muss ein Anteil zwischen 0 und 1 sein.")
        return float(entered)

    main_overrides = {
        group: result
        for index, group in enumerate(GROUPS, 27)
        if (result := weight_override(general, f"R{index}")) is not None
    }
    for i, left in enumerate(GROUPS):
        for j in range(i + 1, len(GROUPS)):
            cell = f"{get_column_letter(14 + j)}{27 + i}"
            choice = value(general, cell)
            if type(choice) in (int, float) and choice in (1, 3):
                scenario.pairwise_main[f"{left}|{GROUPS[j]}"] = int(choice)
            elif len(main_overrides) != 4:
                raise ValueError(f"Hauptvergleich {cell} fehlt oder ist nicht 1/3.")
            provenance.append(source(general, cell))
    scenario.main = (
        dict(main_overrides)
        if len(main_overrides) == 4
        else main_weights_from_pairwise(scenario, current) | main_overrides
    )
    if main_overrides:
        scenario.mode = "direct"
        scenario.rules = WeightRules()
        notes.append(
            "Echte numerische Hauptgewicht-Überschreibungen aus R27:R30 wurden übernommen; "
            "Formelregeln werden nicht still auf diese Projektwerte angewendet."
        )
    for group, sheet in zip(GROUPS, CRITERIA_SHEETS):
        members = [c for c in current if c.group_id == group and c.active]
        overrides = {
            c.id: result
            for c in members
            if (result := weight_override(sheet, f"R{4 + int(c.position.split('.')[1])}"))
            is not None
        }
        choices = {}
        for i, left in enumerate(members):
            left_slot = int(left.position.split(".")[1]) - 1
            for right in members[i + 1 :]:
                right_slot = int(right.position.split(".")[1]) - 1
                cell = f"{get_column_letter(7 + right_slot)}{5 + left_slot}"
                choice = value(sheet, cell)
                if type(choice) in (int, float) and choice in (1, 3):
                    choices[f"{left.id}|{right.id}"] = int(choice)
                elif len(overrides) != len(members):
                    raise ValueError(f"Untervergleich {sheet}!{cell} fehlt oder ist nicht 1/3.")
                provenance.append(source(sheet, cell))
        scenario.pairwise_sub[group] = choices
        sub = (
            dict(overrides)
            if len(overrides) == len(members)
            else calculate_pairwise_weights([c.id for c in members], choices) | overrides
        )
        scenario.sub.update(sub)
        if overrides:
            scenario.mode = "direct"
            notes.append(
                f"{sheet}: echte numerische Untergewicht-Überschreibungen wurden übernommen."
            )
        provenance.extend(
            source(sheet, f"{col}{row}") for col in ("Q", "R") for row in range(5, 16)
        )
    validate_weights(scenario, current)
    for index, group in enumerate(GROUPS, 27):
        cell = f"R{index}"
        stored = cache[general].get(cell)
        if isinstance(stored, (int, float)) and not math.isclose(
            stored, scenario.main[group], abs_tol=1e-8
        ):
            notes.append(f"{general}!{cell}: Cache weicht von der berechneten Gewichtung ab.")
        provenance.append(source(general, cell))
    mandatory = [
        MandatoryCriterion(
            id=f"must-{row - 16}",
            title=_text(value(general, f"B{row}")),
            source=[source(general, f"B{row}")],
        )
        for row in range(17, 25)
        if _text(value(general, f"B{row}"))
    ]
    digest = hashlib.sha256(data).hexdigest()
    return MatrixTemplate(
        id=f"cgp-{digest[:16]}",
        filename=Path(filename).name,
        sha256=digest,
        profiles=profiles,
        selected_profile_id=selected.id,
        current_criteria=current,
        initial_weights=scenario,
        mandatory=mandatory,
        warnings=notes,
        provenance=provenance,
    )


def create_configuration(
    template: MatrixTemplate, profile_id: str | None = None
) -> MatrixConfiguration:
    profile_id = profile_id or template.selected_profile_id
    profile = next((p for p in template.profiles if p.id == profile_id), None)
    if profile is None:
        raise ValueError("Das ausgewählte Maschinenprofil existiert nicht.")
    criteria = [
        c.model_copy(deep=True)
        for c in (
            template.current_criteria
            if profile_id == template.selected_profile_id
            else profile.criteria
        )
    ]
    fill_missing_rubrics(criteria)
    normalize_rubric_provenance(criteria)
    scenario = template.initial_weights.model_copy(deep=True)
    if profile.weights is not None:
        scenario = profile.weights.model_copy(deep=True)
    elif profile_id != template.selected_profile_id:
        # Old row comparisons do not express judgments about another profile's meanings.
        scenario.name = "Neues Profil: Unterkriterien gleich gewichtet"
        scenario.mode = "direct"
        # Explicit numeric project weights retain their editable, unconstrained rule profile.
        scenario.rules = (
            WeightRules()
            if template.initial_weights.rules == WeightRules()
            else _rules(profile.index)
        )
        scenario.pairwise_sub = {}
        scenario.sub = {}
        for group in GROUPS:
            members = [c for c in criteria if c.group_id == group and c.active]
            scenario.sub.update({c.id: 1 / len(members) for c in members})
        if scenario.rules.fixed_main:
            scenario.main = dict(scenario.rules.fixed_main)
    validate_weights(scenario, criteria)
    malus_sources = [
        s for s in template.provenance if s.sheet == "06_Evaluation" and s.cell == "D61"
    ]
    malus = malus_sources[0].value if malus_sources else 0.05
    if type(malus) not in (int, float) or not 0 <= malus <= 1:
        malus = 0.05
    return MatrixConfiguration(
        template=template.model_copy(deep=True),
        profile_id=profile_id,
        criteria=criteria,
        scenarios=[scenario],
        active_scenario_id=scenario.id,
        mandatory=[
            m.model_copy(deep=True)
            for m in (template.mandatory if profile.mandatory is None else profile.mandatory)
        ],
        max_malus=malus,
    )
