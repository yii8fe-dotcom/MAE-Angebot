"""A large tender: about 100 pages of Lastenheft and 50 pages per offer, with known answers.

The case measures scale (does every offer fit one comparison call, how many calls a run
needs) and keeps a sample of planted facts to check accuracy at that size. Values come
from a fixed seed, so the documents and expected.json are reproducible.

    pip install python-docx && python make_documents.py
"""

import json
import random
import sys
from pathlib import Path

from docx import Document
from docx.shared import Pt

HERE = Path(__file__).resolve().parent
OUT = HERE / "documents"
OUT.mkdir(parents=True, exist_ok=True)
rng = random.Random(20261115)

CHAPTERS = [
    ("Fügen und Einpressen", "Einpressstation"),
    ("Schrauben", "Schraubstation"),
    ("Kleben und Dosieren", "Dosierstation"),
    ("Prüfen und Messen", "Prüfstation"),
    ("Kennzeichnen", "Laserstation"),
    ("Fördertechnik", "Werkstückträgerumlauf"),
    ("Handarbeitsplätze", "Handarbeitsplatz"),
    ("Steuerung und Software", "Zellensteuerung"),
    ("Energie und Medien", "Medienversorgung"),
    ("Sicherheit und Ergonomie", "Schutzeinrichtung"),
]
SUBCHAPTERS = ["Prozess", "Mechanik", "Überwachung", "Wartung"]
PARAMETERS = [
    ("Prozesszeit", "s", "max", (6, 30)),
    ("Positioniergenauigkeit", "mm", "max", (0.02, 0.2)),
    ("Kraft", "kN", "min", (2, 40)),
    ("Wiederholgenauigkeit Cmk", "–", "min", (1.33, 1.67)),
    ("Verfügbarkeit", "%", "min", (95, 99)),
    ("Schalldruckpegel", "dB(A)", "max", (70, 80)),
    ("Umrüstzeit", "min", "max", (5, 20)),
    ("Lebensdauer", "Mio. Zyklen", "min", (2, 10)),
]
FILLER = [
    "Die Station ist so auszulegen, dass sie sich in das Gesamtkonzept der Linie einfügt und "
    "die Zugänglichkeit für Bedienung und Instandhaltung jederzeit gewährleistet bleibt.",
    "Die nachfolgenden Angaben beschreiben den Stand der Planung. Abweichungen sind im Angebot "
    "ausdrücklich zu benennen und mit ihren Auswirkungen auf Qualität und Ausbringung zu begründen.",
    "Der Auftraggeber stellt die Bauteilzeichnungen und Prüfvorschriften in der jeweils gültigen "
    "Fassung zur Verfügung. Ältere Fassungen verlieren mit Ausgabe einer neuen Fassung ihre Gültigkeit.",
    "Die Darstellung in diesem Kapitel ist beschreibend. Verbindlich sind die als Anforderungen "
    "gekennzeichneten Aussagen sowie die Werte der Parametertabelle.",
    "Für die Auslegung sind die Umgebungsbedingungen der Fertigungshalle zu berücksichtigen, "
    "insbesondere Temperaturschwankungen zwischen Tag- und Nachtschicht sowie Staubbelastung.",
    "Die Bedienung erfolgt durch angelernte Mitarbeitende im Dreischichtbetrieb; komplexe "
    "Eingriffe sind der Instandhaltung vorbehalten und durch Berechtigungen abzusichern.",
]
SUPPLIERS = {
    "Atlas": ("Angebot_Atlas_Anlagenbau.docx", "Atlas Anlagenbau GmbH", 0.92),
    "Boreas": ("Angebot_Boreas_Automation.docx", "Boreas Automation AG", 0.7),
    "Cirrus": ("Angebot_Cirrus_Systems.docx", "Cirrus Systems GmbH", 0.82),
}


def fmt(value):
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def limit_for(name, kind, bounds):
    low, high = bounds
    value = rng.uniform(low, high)
    return round(value, 2 if high < 5 else 0 if high > 20 else 1)


def offered(limit, kind, fulfil):
    factor = rng.uniform(0.75, 0.97) if fulfil else rng.uniform(1.05, 1.3)
    value = limit * factor if kind == "max" else limit / factor
    return round(value, 3 if limit < 1 else 2 if limit < 10 else 1)


def base_doc(title, subtitle):
    document = Document()
    document.styles["Normal"].font.name = "Arial"
    document.styles["Normal"].font.size = Pt(10)
    document.add_heading(title, 0)
    document.add_paragraph(subtitle)
    return document


def add_table(document, header, rows):
    table = document.add_table(rows=1, cols=len(header))
    table.style = "Table Grid"
    for cell, text in zip(table.rows[0].cells, header, strict=True):
        cell.text = text
    for row in rows:
        for cell, text in zip(table.add_row().cells, row, strict=True):
            cell.text = text
    document.add_paragraph()


# Plan every requirement first: the Lastenheft and all offers derive from this list.
plan = []
for c, (chapter, station) in enumerate(CHAPTERS, 1):
    for s, sub in enumerate(SUBCHAPTERS, 1):
        params = []
        for p, (name, unit, kind, bounds) in enumerate(PARAMETERS, 1):
            number = f"{c}.{s}.{p}"
            limit = limit_for(name, kind, bounds)
            mandatory = p in (1, 2, 4, 5)
            params.append(
                {
                    "number": number,
                    "name": f"{name} {station} {sub}",
                    "unit": unit,
                    "kind": kind,
                    "limit": limit,
                    "priority": "Muss" if mandatory else "Soll",
                }
            )
        duties = [
            f"Die {station} muss für den Teilbereich {sub} eine Störmeldung mit Klartext am "
            f"Bedienpanel ausgeben (Nr. {c}.{s}.D{d})."
            if d == 1
            else f"Die {station} soll im Teilbereich {sub} Verschleißteile ohne Demontage "
            f"benachbarter Baugruppen tauschbar machen (Nr. {c}.{s}.D{d})."
            if d == 2
            else f"Für den Teilbereich {sub} der {station} sind Wartungsintervalle und "
            f"Ersatzteillisten zu dokumentieren (Nr. {c}.{s}.D{d})."
            for d in (1, 2, 3)
        ]
        plan.append({"chapter": c, "title": chapter, "station": station, "sub": sub,
                     "number": f"{c}.{s}", "params": params, "duties": duties})

# ------------------------------------------------------------------------- Lastenheft
lh = base_doc("Lastenheft Montagezentrum MZ-900", "Dokument LH-MZ-900 · Revision 2.0")
add_table(lh, ["Rev.", "Datum", "Änderung"], [["1.0", "02.03.2026", "Erstausgabe"],
                                                 ["2.0", "15.09.2026", "Gesamtüberarbeitung"]])
for c, (chapter, station) in enumerate(CHAPTERS, 1):
    lh.add_heading(f"{c} {chapter}", 1)
    for _ in range(2):
        lh.add_paragraph(rng.choice(FILLER))
    for entry in [e for e in plan if e["chapter"] == c]:
        lh.add_heading(f"{entry['number']} {entry['station']} – {entry['sub']}", 2)
        for _ in range(17):
            lh.add_paragraph(rng.choice(FILLER) + " " + rng.choice(FILLER))
        lh.add_paragraph("Für diesen Teilbereich gelten die folgenden Anforderungen:")
        for duty in entry["duties"]:
            lh.add_paragraph(duty, style="List Bullet")
        add_table(lh, ["Nr.", "Parameter", "Grenzwert", "Einheit", "Prio"], [
            [p["number"], p["name"], ("≤ " if p["kind"] == "max" else "≥ ") + fmt(p["limit"]),
             p["unit"], p["priority"]]
            for p in entry["params"]
        ])
lh.save(OUT / "Lastenheft_Montagezentrum_MZ-900.docx")

# ----------------------------------------------------------------------------- offers
truth = {}
for label, (filename, company, share) in SUPPLIERS.items():
    doc = base_doc(f"Angebot Montagezentrum MZ-900 – {company}", "Angebot zu LH-MZ-900 Rev. 2.0")
    deviations = []
    for c, (chapter, station) in enumerate(CHAPTERS, 1):
        doc.add_heading(f"{c} {chapter}", 1)
        doc.add_paragraph(rng.choice(FILLER))
        for entry in [e for e in plan if e["chapter"] == c]:
            doc.add_heading(f"{entry['number']} {entry['station']} – {entry['sub']}", 2)
            for _ in range(9):
                doc.add_paragraph(rng.choice(FILLER) + " " + rng.choice(FILLER))
            rows = []
            for p in entry["params"]:
                fulfil = rng.random() < share
                value = offered(p["limit"], p["kind"], fulfil)
                truth[(label, p["number"])] = {"fulfilled": fulfil, "value": value, **p}
                rows.append([p["number"], p["name"], fmt(value), p["unit"]])
                if not fulfil:
                    deviations.append(f"{p['number']} {p['name']}: {fmt(value)} {p['unit']}")
            doc.add_paragraph("Die angebotenen Kennwerte für diesen Teilbereich lauten:")
            add_table(doc, ["Nr.", "Parameter", "Angebotener Wert", "Einheit"], rows)
            for duty in entry["duties"]:
                doc.add_paragraph("Bestätigt: " + duty, style="List Bullet")
    doc.add_heading("Abweichungen vom Lastenheft", 1)
    for line in deviations:
        doc.add_paragraph(line, style="List Bullet")
    doc.save(OUT / filename)

# --------------------------------------------------------------------- expected answers
sample = rng.sample(sorted({k[1] for k in truth}), 12)
findings = []
for number in sample:
    for label in SUPPLIERS:
        fact = truth[(label, number)]
        findings.append({
            "requirement": fact["name"],
            "supplier": label,
            "allowed": ["fulfilled"] if fact["fulfilled"] else ["not_fulfilled"],
            "note": f"{fact['number']}: offered {fmt(fact['value'])} {fact['unit']}, limit "
                    f"{'≤' if fact['kind'] == 'max' else '≥'} {fmt(fact['limit'])}.",
        })
failures = {}
for label in SUPPLIERS:
    misses = [truth[(label, n)]["name"] for n in sample
              if truth[(label, n)]["priority"] == "Muss" and not truth[(label, n)]["fulfilled"]]
    if misses:
        failures[label] = misses[:3]
fulfilled = {label: sum(truth[(label, k[1])]["fulfilled"] for k in truth if k[0] == label)
             for label in SUPPLIERS}
order = sorted(SUPPLIERS, key=lambda name: -fulfilled[name])
planted = len(plan) * (len(PARAMETERS) + 3)
case = {
    "schema": "mae-evaluation-case-v1",
    "id": "grossprojekt-montagezentrum",
    "description": "Scale case: about 100 pages of Lastenheft with about 440 planted requirements "
                   "and three offers of about 50 pages; parameter values from a fixed seed.",
    "profile_id": "cgp-05",
    "reference": "Lastenheft_Montagezentrum_MZ-900.docx",
    "offers": {label: values[0] for label, values in SUPPLIERS.items()},
    "planted_requirements": planted,
    "catalogue": {
        "min_requirements": int(planted * 0.7),
        "max_requirements": int(planted * 1.3),
        "required": [p["name"] for p in plan[0]["params"][:4]] + ["Störmeldung", "Wartungsintervall"],
        "general": [],
        "forbidden": ["Erstausgabe", "Gesamtüberarbeitung"],
    },
    "findings": findings,
    "mandatory_failures": failures,
    "ranking": [[order[0], order[-1]]],
    "thresholds": {
        "findings_accuracy": 0.85,
        "result_coverage": 0.95,
        "required_catalogue": 0.85,
        "scored_share": 0.7,
        "max_not_evidenced_share": 0.2,
        "max_noise_requirements": 0,
    },
}
(HERE / "expected.json").write_text(json.dumps(case, ensure_ascii=False, indent=2) + "\n", "utf-8")
print(sorted(p.name for p in OUT.iterdir()), "planted", planted, "fulfilled", fulfilled)
