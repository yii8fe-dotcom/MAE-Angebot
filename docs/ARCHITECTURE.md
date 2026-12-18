# Architektur

MAE Agent ist eine lokale FastAPI-Anwendung mit Browseroberfläche, die als Windows-Programm
ausgeliefert wird. Der Python-Code in `app/` ist in Schichten geteilt; an den beiden echten
Außengrenzen (Modellanbieter und gespeicherte Originaldokumente) liegen Ports. Die Regeln dieser
Seite prüft `tests/test_architecture.py` bei jedem Testlauf.

## Schichten

```
app/
├── main.py            HTTP-App und Lebenszyklus
├── bootstrap.py       Verdrahtung: verbindet Adapter mit den Ports
├── domain/            Modelle und deterministische Regeln; kein I/O, keine Modellaufrufe
├── application/       Anwendungsfälle
│   ├── ports.py       was die Anwendungsfälle von außen brauchen
│   ├── token_meter.py meldet Verbrauch und Zeit jedes Modellaufrufs und Durchlaufs an das lokale Verzeichnis
│   ├── workflow/      Start, Pause, Fortsetzung eines Vergleichs
│   ├── analysis/      Quellenpakete, Prompts, Modellaufgaben, Pipeline-Stufen
│   ├── ingestion/     Seiten und Bilder lesen
│   ├── evaluation/    Punkt- und Gewichtungsvorschläge
│   └── chat/          Analyse-Chat
├── adapters/
│   ├── inbound/       treiben die Anwendung: api/ (HTTP), desktop/ (Windows-Programm)
│   └── outbound/      werden benutzt: copilot/, persistence/, documents/, reporting/
├── infrastructure/    gemeinsame Technik (Pfade, Budgets, Hashes, Worker-Pool) und diagnostics/
└── support/           Verbindungstest, Provider-Probe, Jobdiagnose
```

### Erlaubte Abhängigkeiten

| Schicht                  | darf importieren                                   |
| ------------------------ | -------------------------------------------------- |
| `infrastructure`         | nur `infrastructure`                               |
| `domain`                 | `domain`, `infrastructure`                         |
| `application`            | `application`, `domain`, `infrastructure`          |
| `adapters/outbound`      | `adapters/outbound`, `domain`, `infrastructure`    |
| `adapters/inbound`, `support`, `main`, `bootstrap` | alles; nichts darf sie importieren |

Importe innerhalb von Funktionen zählen mit: sie verbergen eine Abhängigkeit nur vor Python,
nicht vor dem Test. Importzyklen gibt es keine, und der Test lässt keine neuen zu.

## Ports

`app/application/ports.py` definiert, was die Anwendungsfälle von außen brauchen:

| Port             | Zweck                                                                 | Adapter                                              |
| ---------------- | --------------------------------------------------------------------- | ---------------------------------------------------- |
| `ModelProvider`  | Client-Lebenszyklus, Modellkatalog und -grenzen, Fehlertexte, Zugang  | `adapters/outbound/copilot/provider.py`              |
| `DocumentReader` | Originale erneut lesen, Word-Bilder, PDF-Seiten, PDF-Extraktor, Datenordner | `adapters/outbound/documents/reader.py`        |
| `UsageSink`      | Von Copilot gemeldeten Token-Verbrauch speichern                      | `adapters/outbound/persistence/usage_store.py`       |

`ModelClient` und `ModelSession` beschreiben die Sitzungsform des Copilot SDK
(`create_session` → `send_and_wait` → `abort`/`disconnect`), die die Anwendungsfälle direkt
benutzen; Sitzungsaufrufe und ihre Diagnosenamen bleiben dadurch unverändert.

Anwendungsfälle holen die Adapter über `model_provider()` und `document_reader()`.
`bootstrap.wire()` verbindet sie; `app.main`, `desktop.main()`, `tests/conftest.py` und
`scripts/evaluate_mapping.py` rufen es auf. Tests ersetzen einzelne Methoden am Port-Objekt,
zum Beispiel `monkeypatch.setattr(model_provider(), "new_client", ...)`.

`app.main` verbindet `UsageSink` beim Start, weil das Verzeichnis im Datenordner liegt; Skripte
zeichnen keinen Verbrauch auf. Wer eine neue Copilot-Sitzung öffnet, erzeugt vorher
`usage_meter(...)` und übergibt ihm jedes SDK-Ereignis, sonst fehlt der Verbrauch in der Anzeige.

Die übrige Speicherung braucht keinen eigenen Port: der Store wird den Anwendungsfällen übergeben
(`Engine(store)`, `StructuredTaskRunner(project, client, store)`).

## Feste Annahmen, die jede Änderung einhalten muss

- **Datenordner und Startreihenfolge:** `store.DATA_DIR` wird beim Import von `store` gelesen.
  Das Windows-Programm setzt `MAE_DATA_DIR` erst in `desktop_runtime.prepare()`. Die Adapter
  hinter den Ports importieren ihre Module deshalb erst beim Aufruf; `bootstrap.wire()` lädt
  `store` nicht.
- **Prompt- und Versionskennungen** (`PROMPT_VERSION`, `SYSTEM_POLICY_VERSION`, Prompttexte,
  `EVIDENCE_VERSION`, `WORD_IMPORT_VERSION`) binden gespeicherte Jobs über ihren Hash. Sie
  ändern sich nur mit Absicht.
- **`infrastructure/fingerprint.py`:** dieselbe JSON-Eingabe ergibt immer denselben Hash; Job-,
  Beleg- und Issue-Kennungen sind gespeichert.
- **Vertrauenswürdige Module:** `_TRUSTED_MODULES` in `diagnostics/diagnostic_errors.py` legt fest,
  von welchen Modulen Fehlermeldungen, Dateinamen und Funktionsnamen in Diagnosen erscheinen. Wer
  ein solches Modul verschiebt oder eine Klasse daraus herauslöst, ändert die Diagnoseausgabe. Ein
  Test prüft, dass jeder dort genannte Modulname existiert.
- **Wurzel des Checkouts:** `infrastructure/paths.resource_root()` leitet sie aus der Pakettiefe
  des Moduls ab, nicht aus einer festen Anzahl Elternordner.
- **Versionsnummer:** `infrastructure/release.APP_VERSION`; ein Test vergleicht sie mit
  `pyproject.toml`.

## Browseroberfläche

```
frontend/
├── index.html, tsconfig.json, public/, build.lock.json, check.lock.json
└── src/
    ├── main.tsx, App.tsx, styles.css, styles/
    ├── api/          HTTP-Client und gemeinsame Typen
    ├── shared/       Sitzungszustand, Modelloptionen, Anforderungsreihenfolge, components/, hooks/
    └── features/     workflow, matrix, decision, documents, chat, connection
```

Jedes Feature enthält seine Ansicht, Komponenten, Logik und Tests. `web/` ist das geprüfte,
ausgelieferte Paket; sein Manifest enthält den Hash der Quellen (einschließlich
`frontend/build.lock.json` und `scripts/build_frontend.py`). Nach Änderungen daran
`scripts/build_frontend.py` ausführen und `web/` mit einchecken. Das laufende Programm liest
Favicon und Fenstersymbol aus `web/`, nicht aus `frontend/`.

## Weitere Ordner

| Ordner       | Inhalt                                                                          |
| ------------ | ------------------------------------------------------------------------------- |
| `resources/` | mitgelieferte Standardmatrix und Excel-Bewertungsvorlage (Laufzeit)             |
| `packaging/` | PyInstaller-Spezifikation, Einstiegsskript, NSIS-Installer, Lock für den Windows-Build |
| `scripts/`   | Build, Prüfungen, Importe und Auswertungen; Tests dazu in `tests/tooling/`      |
| `tests/`     | gleiche Ordnerstruktur wie `app/`; `tests.ROOT` ist die Wurzel des Checkouts   |
