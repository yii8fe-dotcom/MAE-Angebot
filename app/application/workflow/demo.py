"""Deterministic fixtures. Demo judgments are never applied to uploaded documents."""

import hashlib

from app.domain.models import (
    Assessment,
    Document,
    Evidence,
    Project,
    Requirement,
    Section,
    Supplier,
)

SPEC = [
    (
        "Taktzeit der Anlage",
        "Die Taktzeit darf im Automatikbetrieb höchstens 30 Sekunden pro Bauteil betragen.",
        "Leistung",
        "Muss",
    ),
    (
        "Technische Verfügbarkeit",
        "Die technische Verfügbarkeit muss mindestens 98 % im Dreischichtbetrieb erreichen.",
        "Leistung",
        "Muss",
    ),
    (
        "Schnittstelle OPC UA",
        "Eine OPC-UA-Schnittstelle muss lesenden und schreibenden Zugriff auf Prozessdaten unterstützen.",
        "Integration",
        "Muss",
    ),
    (
        "Rückverfolgbarkeit",
        "Jedes Bauteil muss über eine eindeutige Seriennummer mit allen Prozessdaten für zehn Jahre rückverfolgbar sein.",
        "Qualität",
        "Muss",
    ),
    (
        "Umrüstzeit",
        "Ein Produktwechsel muss ohne Spezialwerkzeug in höchstens 15 Minuten möglich sein.",
        "Flexibilität",
        "Soll",
    ),
    (
        "Schallpegel",
        "Der Schallpegel am Bedienplatz darf bei Nennleistung 75 dB(A) nicht überschreiten.",
        "Ergonomie",
        "Muss",
    ),
    (
        "Aufstellfläche",
        "Die Anlage darf eine Aufstellfläche von 6,0 m × 4,0 m nicht überschreiten.",
        "Infrastruktur",
        "Muss",
    ),
    (
        "Bedienoberfläche",
        "Die Bedienoberfläche muss auf Deutsch und Englisch umschaltbar sein.",
        "Bedienung",
        "Muss",
    ),
    (
        "Ersatzteilversorgung",
        "Der Lieferant muss die Ersatzteilversorgung für mindestens zehn Jahre zusagen.",
        "Service",
        "Muss",
    ),
    (
        "Energieverbrauch",
        "Die elektrische Leistungsaufnahme darf im Automatikbetrieb im Mittel 12 kW nicht überschreiten.",
        "Nachhaltigkeit",
        "Soll",
    ),
    (
        "Abnahmetest",
        "Ein Werksabnahmetest mit 500 aufeinanderfolgenden Gutteilen ohne Nacharbeit muss enthalten sein.",
        "Abnahme",
        "Muss",
    ),
    (
        "Liefertermin",
        "Die Lieferung muss spätestens 24 Wochen nach Auftragseingang erfolgen.",
        "Termin",
        "Muss",
    ),
]

# One literal offer statement per requirement, per fictional supplier.
STATEMENTS = [
    [
        "Die Taktzeit beträgt im Automatikbetrieb 28 Sekunden pro Bauteil.",
        "Die technische Verfügbarkeit beträgt mindestens 98,5 % im Dreischichtbetrieb.",
        "OPC UA ist für lesenden und schreibenden Zugriff auf alle Prozessdaten enthalten.",
        "Seriennummer und sämtliche Prozessdaten werden zehn Jahre gespeichert und bleiben rückverfolgbar.",
        "Ein Produktwechsel dauert zwölf Minuten und erfordert kein Spezialwerkzeug.",
        "Am Bedienplatz werden bei Nennleistung 72 dB(A) eingehalten.",
        "Die Aufstellfläche beträgt 5,8 m × 3,9 m.",
        "Die Bedienoberfläche ist zwischen Deutsch und Englisch umschaltbar.",
        "Die Ersatzteilversorgung wird für zehn Jahre zugesagt.",
        "Die mittlere elektrische Leistungsaufnahme im Automatikbetrieb beträgt 11 kW.",
        "Der Werksabnahmetest umfasst 500 aufeinanderfolgende Gutteile ohne Nacharbeit.",
        "Die Lieferung erfolgt 26 Wochen nach Auftragseingang.",
    ],
    [
        "Die Taktzeit beträgt im Automatikbetrieb 32 Sekunden pro Bauteil.",
        "Eine technische Verfügbarkeit von mindestens 98 % im Dreischichtbetrieb wird zugesagt.",
        "OPC UA ist im Grundumfang für lesenden Zugriff enthalten. Schreibzugriff wird als kostenpflichtige Option angeboten.",
        "Seriennummer und alle Prozessdaten bleiben zehn Jahre rückverfolgbar.",
        "Der werkzeuglose Produktwechsel dauert zehn Minuten.",
        "Bei Nennleistung beträgt der Schallpegel am Bedienplatz 74 dB(A).",
        "Die Aufstellfläche beträgt 5,5 m × 3,8 m.",
        "Die Bedienoberfläche unterstützt Deutsch und Englisch.",
        "Die Ersatzteilversorgung wird für mindestens zehn Jahre zugesagt.",
        "Zur mittleren elektrischen Leistungsaufnahme im Automatikbetrieb liegt keine Angabe vor.",
        "Der Werksabnahmetest mit 500 aufeinanderfolgenden Gutteilen ohne Nacharbeit ist enthalten.",
        "Die Lieferung erfolgt 22 Wochen nach Auftragseingang.",
    ],
    [
        "Die Taktzeit beträgt im Automatikbetrieb 29 Sekunden pro Bauteil.",
        "Die technische Verfügbarkeit beträgt 97 % im Dreischichtbetrieb.",
        "OPC UA unterstützt lesenden und schreibenden Zugriff auf die Prozessdaten.",
        "Alle Prozessdaten werden bauteilbezogen über die Seriennummer gespeichert. Die Aufbewahrungsdauer beträgt fünf Jahre.",
        "Der Produktwechsel dauert 14 Minuten ohne Spezialwerkzeug.",
        "Bei Nennleistung werden am Bedienplatz 73 dB(A) eingehalten.",
        "Die Anlage benötigt 6,2 m × 4,0 m Aufstellfläche.",
        "Die Bedienoberfläche ist auf Deutsch und Englisch verfügbar.",
        "Die Ersatzteilversorgung wird für zehn Jahre garantiert.",
        "Die mittlere Leistungsaufnahme im Automatikbetrieb beträgt 10,5 kW.",
        "Ein Werksabnahmetest ist enthalten; die Prüflosgröße und Nacharbeitsfreiheit sind nicht festgelegt.",
        "Die Lieferung erfolgt 24 Wochen nach Auftragseingang.",
    ],
    [
        "Die Taktzeit beträgt im Automatikbetrieb 27 Sekunden pro Bauteil.",
        "Die technische Verfügbarkeit liegt bei mindestens 99 % im Dreischichtbetrieb.",
        "OPC UA mit lesendem und schreibendem Prozessdatenzugriff ist enthalten.",
        "Alle Prozessdaten sind über eine eindeutige Seriennummer zehn Jahre rückverfolgbar.",
        "Ein Produktwechsel ist werkzeuglos in 15 Minuten möglich.",
        "Zum Schallpegel am Bedienplatz bei Nennleistung wird keine Zusage getroffen.",
        "Die Aufstellfläche beträgt 6,0 m × 4,0 m.",
        "Deutsch und Englisch können in der Bedienoberfläche umgeschaltet werden.",
        "Die Ersatzteilversorgung wird für zehn Jahre zugesagt.",
        "Die mittlere elektrische Leistungsaufnahme beträgt im Automatikbetrieb 11,5 kW.",
        "Der Werksabnahmetest umfasst 500 aufeinanderfolgende Gutteile ohne Nacharbeit.",
        "Die Lieferung erfolgt spätestens 23 Wochen nach Auftragseingang.\nAbweichende Terminangabe im Anhang: Lieferung 28 Wochen nach Auftragseingang.",
    ],
]

EXCEPTIONS = {
    (0, 11): (
        "not_fulfilled",
        "26 Wochen überschreiten die geforderten 24 Wochen um zwei Wochen.",
        "Kann die Lieferung verbindlich auf spätestens 24 Wochen vorgezogen werden?",
    ),
    (1, 0): (
        "not_fulfilled",
        "32 Sekunden überschreiten die zulässige Taktzeit von 30 Sekunden.",
        "Welche Anpassung ermöglicht höchstens 30 Sekunden pro Bauteil?",
    ),
    (1, 2): (
        "partial",
        "Lesender Zugriff ist enthalten; der geforderte Schreibzugriff ist nur eine kostenpflichtige Option.",
        "Bitte den Schreibzugriff verbindlich in den Angebotsumfang aufnehmen.",
    ),
    (1, 9): (
        "not_evidenced",
        "Das Angebot nennt keinen Wert für die mittlere Leistungsaufnahme. Eine Erfüllung ist nicht belegt.",
        "Bitte die mittlere Leistungsaufnahme im Automatikbetrieb angeben.",
    ),
    (2, 1): (
        "not_fulfilled",
        "Die zugesagten 97 % unterschreiten die geforderten 98 %.",
        "Kann eine Verfügbarkeit von mindestens 98 % zugesichert werden?",
    ),
    (2, 3): (
        "partial",
        "Die Rückverfolgung ist vorhanden; die Daten werden jedoch nur fünf statt zehn Jahre aufbewahrt.",
        "Bitte eine Aufbewahrungsdauer von zehn Jahren zusagen.",
    ),
    (2, 6): (
        "not_fulfilled",
        "Die Anlagenlänge von 6,2 m überschreitet die erlaubten 6,0 m.",
        "Ist eine Ausführung innerhalb der maximalen Aufstellfläche möglich?",
    ),
    (2, 10): (
        "partial",
        "Der Abnahmetest ist enthalten. Eine Folge von 500 Gutteilen ohne Nacharbeit wird nicht zugesagt.",
        "Bitte Prüflosgröße und Nacharbeitsfreiheit verbindlich bestätigen.",
    ),
    (3, 5): (
        "not_evidenced",
        "Ohne zugesagten Schallpegel kann die Einhaltung von 75 dB(A) nicht bestätigt werden.",
        "Bitte einen garantierten Schallpegel bei Nennleistung angeben.",
    ),
    (3, 11): (
        "contradictory",
        "Hauptangebot und Anhang nennen 23 beziehungsweise 28 Wochen. Der verbindliche Termin ist unklar.",
        "Welcher Termin gilt verbindlich und wird der Höchstwert von 24 Wochen eingehalten?",
    ),
}


def make_document(doc_id: str, name: str, kind: str, texts: list[str]) -> Document:
    content = "\n\n".join(texts).encode()
    return Document(
        id=doc_id,
        name=name,
        kind=kind,
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        sections=[
            Section(id=f"s{i + 1}", label=f"Abschnitt {i + 1}", text=t) for i, t in enumerate(texts)
        ],
    )


def create_demo() -> Project:
    requirements = [
        Requirement(
            id=f"REQ-{i + 1:03}",
            title=s[0],
            text=s[1],
            category=s[2],
            priority=s[3],
            source=f"Anforderungen!Zeile {i + 2}",
        )
        for i, s in enumerate(SPEC)
    ]
    documents = [
        make_document(
            "catalog", "Anforderungskatalog.xlsx", "catalog", [r.text for r in requirements]
        ),
        make_document(
            "reference",
            "Referenzlastenheft.md",
            "reference",
            [
                "FIKTIVES BEISPIEL – Montageanlage M-240.\nSpezifikation für eine automatisierte Montageanlage. Alle Werte beziehen sich auf Nennleistung und Standardbauteile. Optionen gelten nur bei ausdrücklicher Aufnahme in den Lieferumfang."
            ]
            + [s[1] for s in SPEC],
        ),
    ]
    names = ["Nordwerk", "Vektor Automation", "RheinTec", "Novatec"]
    suppliers = []
    for index, name in enumerate(names):
        doc_id = f"offer-{index}"
        documents.append(
            make_document(
                doc_id,
                f"Angebot_{name.replace(' ', '_')}.md",
                "offer",
                [f"FIKTIVES BEISPIEL – Angebot {name} für die Montageanlage M-240."]
                + STATEMENTS[index],
            )
        )
        suppliers.append(Supplier(id=f"supplier-{index}", name=name, document_id=doc_id))
    return Project(
        name="Montageanlage M-240",
        is_demo=True,
        documents=documents,
        requirements=requirements,
        suppliers=suppliers,
    )


def demo_assessment(project: Project, req_index: int, supplier_index: int) -> Assessment:
    if not project.is_demo:
        raise ValueError("Demobewertungen sind nur für die mitgelieferten Beispieldaten verfügbar.")
    supplier = project.suppliers[supplier_index]
    text = STATEMENTS[supplier_index][req_index]
    status, rationale, clarification = EXCEPTIONS.get(
        (supplier_index, req_index),
        ("fulfilled", f"Die Angebotszusage erfüllt die Anforderung: {text}", ""),
    )
    quotes = text.split("\n") if status == "contradictory" else [text]
    return Assessment(
        status=status,
        rationale=rationale,
        clarification=clarification,
        evidence=[
            Evidence(document_id=supplier.document_id, section_id=f"s{req_index + 2}", quote=q)
            for q in quotes
        ],
    )
