# MAE Agent

Lokale Anwendung für den belegten technischen Angebotsvergleich mit einer hinterlegten CGP-Standardmatrix: Maschinentyp auswählen, bei Bedarf eigene Anforderungen ergänzen und ein gemeinsames Referenzlastenheft mit bis zu acht Lieferanten vergleichen. Das Backend läuft mit **uv, FastAPI und Uvicorn**; die Oberfläche verwendet React und TypeScript.

## Schnellstart

`MAE-Agent-Setup.exe` aus dem neuesten
[GitHub Release](https://github.com/SelcukNakay/MAE-Angebotsvergleich/releases/latest)
herunterladen und installieren. Python, uv oder Node.js werden dafür nicht benötigt.

Beim ersten Start wird ein lokales Demo-Projekt angezeigt. Bestehende lokale
Projekte werden nicht ersetzt. Für neue Analysen wird der persönliche
Copilot-Zugang auf dem Zielrechner eingerichtet; Zugangsdaten sind nicht
Bestandteil des Downloads.

## Windows-Anwendung ohne Entwicklungswerkzeuge

Das Windows-Paket enthält `MAE-Agent-Setup.exe`, `MAE-Agent-Portable.zip` und die
fertige Anwendung. Zum Installieren den Installer öffnen; zum portablen Betrieb
das ZIP vollständig entpacken und `MAE-Agent.exe` starten. `_internal` gehört zur
EXE. Python, uv, Node.js und eine IDE werden auf dem Zielcomputer nicht benötigt.

Die EXE startet einen lokalen Dienst auf einem freien Port und öffnet die
Oberfläche in einem eigenen Edge- oder Chrome-Anwendungsfenster mit separatem
Browserprofil. Doppelte Starts öffnen dieselbe Instanz. Andere Browserfenster
und Tabs bleiben beim Beenden offen. Edge und Chrome werden in den üblichen
Programmordnern und über die Windows-Registrierung (App Paths) gefunden. Falls
keiner verfügbar ist oder der Browser beim Start ohne Fenster abstürzt (etwa durch
Firmenrichtlinien), öffnet sich der Standardbrowser; dessen Tab muss gegebenenfalls von Hand
geschlossen werden. Im nativen Fenster unter
**Zugang und Einstellungen** den persönlichen Copilot-Token einrichten; ein
vorbereiteter GitHub-Link und eine Einrichtungshilfe sind enthalten. Der Token
wird mit Windows DPAPI verschlüsselt im Benutzerprofil gespeichert. Die EXE
übernimmt keine `.env`, fremden Anmeldungen oder Zugangsdaten aus VS Code.

Projekte, Einstellungen und begrenzte Protokolle liegen unter
`%LOCALAPPDATA%\MAE-Agent`. Updates und die Deinstallation erhalten diese Daten.
Ein vorhandenes Profil unter dem früheren Namen `%LOCALAPPDATA%\MEA-Agent` wird
weiterverwendet, solange kein MAE-Profil existiert; Projekte und Zugang bleiben erhalten.
Für eine Sicherung die App beenden und den gesamten Ordner kopieren. Auf einem
anderen Windows-Konto oder Computer muss der Zugang erneut eingerichtet werden.
Das **X am kleinen Startfenster** blendet nur dieses Fenster aus. Die Hauptseite
und laufende Aufgaben bleiben geöffnet; die Einstellungen sind weiterhin über
die Seitenleiste erreichbar. **Beenden** in der Hauptseite oder
**Anwendung beenden** im Startfenster
beendet auch den lokalen Dienst und das eigene Anwendungsfenster. Aktive Analysen werden dabei mit ihrem bisherigen
Fortschritt pausiert, Chatantworten gestoppt.

F5 und Neuladen erhalten im selben Tab den ausgewählten Vergleich, die Ansicht,
Modelloptionen, Filter, offene Details und Eingabeentwürfe. Auch ausgewählte,
noch nicht hochgeladene Dateien werden lokal für das Neuladen gesichert.
Kriterien- und Bewertungsentwürfe bleiben Entwürfe, bis „Änderungen speichern“
gewählt wird; zwischenzeitliche Änderungen am Projekt werden weiterhin erkannt.
Laufende Analysen und Chatantworten werden nach F5 erneut abgefragt.
Die Wiederherstellung von Entwürfen gilt für das Neuladen im bestehenden Tab;
dauerhaft übernommene Projekte und Ergebnisse werden im Datenordner gespeichert.

Die Paketprüfung testet die echte EXE mit einem isolierten Profil, ausschließlich
Windows-Systemverzeichnissen auf `PATH`, ohne geerbte Zugangsdaten und einschließlich
PDFium, Excel, vollständigem Demoablauf, Pause/Fortsetzen, Wiederherstellung und Export.
Ein Live-Test ist separat und ausdrücklich freizugeben. Das Paket ist nicht digital
signiert; eine Unternehmensfreigabe kann für die Verteilung erforderlich sein.
Die optionale externe PDF-Extractor-Anwendung wird separat bereitgestellt.

### Windows-Paket selbst bauen

Auf Windows x64 mit uv:

```powershell
.\build-windows.ps1
```

Der Build nutzt `uv.lock`, PyInstaller und den per SHA-256 festgeschriebenen
NSIS-Compiler aus `packaging/windows-build.lock.json`. Die vom SDK festgeschriebene
native Copilot-Runtime wird aus dem offiziellen Release geladen und geprüft.
Lizenzen und unveränderte Laufzeitdateien werden mitgeliefert. Eine vorhandene
Ausgabe wird nicht überschrieben; bei einem weiteren Build `-Output` auf einen
neuen Ausgabeordner setzen. Die Ausgabe enthält Prüfsummen und einen Prüfbericht.

Beim Installieren eines neuen Pakets wird die registrierte Vorversion automatisch
über ihren eigenen Deinstaller bereinigt. Das neue Paket wird davor vollständig
entpackt und offline geprüft. Projekte, Dokumente und Einstellungen bleiben im
separaten Datenordner erhalten. Details zu Schutzprüfungen, Grenzen und lokalen
Upgradetests: [Windows-Updates](docs/windows-updates.md).

```powershell
uv run --group build python scripts/test_windows_package.py dist/MAE-Agent-Windows/MAE-Agent/MAE-Agent.exe --report dist/MAE-Agent-Windows/package-tests.json
```

### Windows-Paket als GitHub Release veröffentlichen

Der Workflow unter `.github/workflows/windows-release.yml` baut das Paket auf
einem frischen Windows-x64-Runner, prüft die EXE und veröffentlicht Installer,
portable ZIP, Prüfsummen und Prüfbericht. Für eine Veröffentlichung einen Tag
pushen:

```powershell
git tag v0.1.0
git push origin v0.1.0
```

## Start aus dem Quellcode unter Windows

Voraussetzung ist **uv**; Python 3.13 kann uv bei Bedarf bereitstellen. **Node.js und npm werden weder für die Installation und den Betrieb noch für den Neuaufbau der Oberfläche benötigt.** Die fertige Browseroberfläche wird im Ordner `web` mitgeliefert. Python-Abhängigkeiten stehen in `uv.lock`, Browserbibliotheken und native Buildwerkzeuge in `frontend/build.lock.json`.

```powershell
uv sync --frozen
uv run python -m app.adapters.inbound.desktop.frontend_assets
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Die Oberfläche liegt dann unter **http://127.0.0.1:8000**. `app.adapters.inbound.desktop.frontend_assets` prüft, ob das mitgelieferte Oberflächenpaket zum Quellcode passt. Nach Änderungen in `frontend/` meldet es einen Fehler; dann zuerst `uv run python scripts/build_frontend.py` ausführen. Ein anderer Port ist mit `--port 8002` möglich.

Lokale Einstellungen können in einer `.env` im Projektordner stehen und werden mit `--env-file .env` an Uvicorn übergeben. `.env` ist von Git ausgeschlossen. Unterstützte Einträge, alle optional außer dem Token:

```dotenv
COPILOT_GITHUB_TOKEN=
# Optionaler separater lastenheft-extraktor (anderer Port als MAE), navidc oder paddleocr-vl-1.6
PDF_EXTRACTOR_URL=http://127.0.0.1:8001
PDF_EXTRACTOR_MODEL=navidc
# Absoluter Datenordner, Standard: .local/data im Projekt
MAE_DATA_DIR=C:/MAE-data
# Freigegebener nativer SDK-Wrapper samt Laufzeitordner (keine JavaScript-Wrapper)
COPILOT_CLI_PATH=C:/path/to/copilot-runtime.exe
COPILOT_SKIP_CLI_DOWNLOAD=1
# Ressourcenmessung der Diagnose (Sekunden) bzw. 0 zum Abschalten
MAE_DIAGNOSTICS_RESOURCE_INTERVAL_SECONDS=15
MAE_DIAGNOSTICS_RESOURCES=0
```

Zugangsdaten werden nicht aus VS Code oder anderen Anmeldungen übernommen. Keine Zugangsdaten in eingecheckte Dateien oder Browserfelder kopieren.

Ein frischer GitHub-Download enthält die fertige Oberfläche. Für einen manuellen Neuaufbau genügt `uv run python scripts/build_frontend.py`: Python lädt festgeschriebene Pakete mit geprüften SHA-512-Prüfsummen und startet ausschließlich den eigenständigen [esbuild-Compiler](https://esbuild.github.io/getting-started/#download-a-build). npm-Skripte werden nicht ausgeführt. Browser-JavaScript bleibt Teil der Oberfläche und läuft im Browser.

## Sofort ausprobieren

1. **Demo-Analyse starten**: 12 fiktive Anforderungen werden gegen vier fiktive Angebote geprüft. Die 48 Bewertungen sind vorbereitete Testdaten; dabei erfolgen keine KI-Anfragen.
2. **Pausieren**, **Fortsetzen** und **Stoppen** ausprobieren. Abgeschlossene Schritte bleiben gespeichert.
3. Eine Bewertung anklicken: Begründung, Quellenbeleg, Rückfrage und Prüfprompt ansehen.
4. Nach Status oder Suchbegriff filtern und die Matrix als Excel exportieren.
5. Unter **Dokumente** lassen sich ein Beispieldatei-ZIP und eine Excel-Vorlage herunterladen. Eigene Uploads werden ausschließlich im Copilot-Modus bewertet.

## Bewertungsmatrix verwenden

1. Unter **Neuer Vergleich** eines der 15 **Profile** auswählen. Standardkriterien, Erklärungen, Muss-Prüfungen und Gewichte werden automatisch übernommen; eine Excel-Datei muss nicht hochgeladen werden. Die Standardinhalte lassen sich vor dem Anlegen ansehen.
2. Optional eigene Anforderungen mit Titel, Sollwert, Verbindlichkeit und Kriterienzuordnung ergänzen. Referenzlastenheft auswählen und je Lieferant ein Hauptangebot hinzufügen. Anlagen, Referenznachträge, neue Lieferanten und ausdrücklich ersetzte Dokumentversionen können später unter **Dokumente** ergänzt werden. Alte Originale und der verwendete Standardstand bleiben für die Historie erhalten.
3. Unter **Entscheidung → Kriterien & Gewichtung** weitere Anforderungen und Bewertungskriterien ergänzen sowie Anwendbarkeit, Muss-Eigenschaften, Bewertungsrubriken und Gewichtungsszenarien festlegen. Standardtexte bleiben erhalten. Neue bewertete Kriterien benötigen eine ausdrücklich festgelegte Gewichtung. Hauptgewichte und Untergewichte je aktiver Gruppe ergeben jeweils 100 %. Normalisierung erfolgt nur als ausdrückliche Vorschauaktion.
4. Referenz und Angebote analysieren. Das Referenzlastenheft wird einmal in belegte Einzelanforderungen erschlossen und den aktiven Kriterien zugeordnet. Nicht zugeordnete Anforderungen bleiben sichtbar. Die Angebotsprüfung unterscheidet erfüllt, teilweise erfüllt, nicht erfüllt, nicht nachgewiesen und widersprüchlich.
5. Die Punkte entstehen autonom nach der Regel der Excel-Vorlage (`06_Evaluation`): ganze Punkte von 0 bis 10, je Kriterium erhält die beste Lösung **immer 10**. Jeder Lieferant mit lesbarem Angebot bekommt eine Punktzahl; gleichwertige Lösungen erhalten gleiche Punkte, und eine nicht beschriebene Eigenschaft bringt keinen Vorteil. Datenlücken fließen in die Bewertung ein, erscheinen aber nicht als Hinweis in jeder Zelle; je Zelle gibt es eine kurze Begründung und höchstens zwei wesentliche Hinweise. Status wird nie pauschal auf 10/5/0 Punkte abgebildet. Unter **Entscheidungsmatrix → Entscheidung** zeigt die Kriterienmatrix je Lieferant Punkte, Begründung und Hinweise mit demselben Text wie die Excel. Die Punkte gelten ohne manuelle Freigabe; Korrekturen sind optional, erfolgen je Kriterienzeile für alle Lieferanten gemeinsam, müssen die 10er-Regel einhalten und bleiben bei einer erneuten Punktevergabe erhalten. Für Lieferantenkriterien wie Liefertreue, LEB/LPB-Ergebnis oder Kommunikation kann je Lieferant ein optionales Feld **Interne Lieferanteninformationen** gefüllt werden; ohne Angabe werden diese Kriterien neutral (alle 10) bewertet. Werden diese Angaben nach der Punktevergabe geändert, gelten die Punkte als veraltet, bis „Punkte neu berechnen“ einen neuen Lauf startet. Die Startübersicht zeigt vorab, welche Einzelurteile erhalten bleiben, welche neu geprüft und wie viele PDF-Seiten gelesen werden.
6. Gewichte ändern oder Szenarien wechseln: Beiträge, Summen, technischer Malus und technischer Rang werden ohne erneute KI-Aufrufe berechnet. Inhalts-, Dokument- und Modelländerungen erzeugen eine neue Version und machen betroffene Bestätigungen ungültig. Die frühere Version bleibt über die Historie abrufbar.

Die maximal erreichbare technische Summe ist **1000 = 100 × Summe(Punkte × Hauptgewicht × Untergewicht)**, genau wie in der Excel-Vorlage. Das Ergebnis ist vollständig, sobald alle gewichteten Kriterien Punkte haben, jede Kriterienzeile eine 10 enthält und die Analyse ohne Verarbeitungsfehler durchlaufen ist; eine manuelle Freigabe ist nicht nötig. Muss-Anforderungen werden aus dem Analyseergebnis beurteilt: Ein laut Angebot nicht erfüllter Muss-Punkt wird beim Lieferanten markiert („Muss-Hinweis“), der Lieferant bleibt aber in der Rangfolge. Ausgeschlossen wird nur bei einem manuell bestätigten Verstoß. Muss-Hinweise werden je Lieferant in einer Zeile zusammengefasst. Höhere Punktesummen stehen vorn; Gleichstände erhalten denselben Rang. Fehlende Werte bleiben offen. Der technische Malus aus `06_Evaluation` bleibt erhalten; gleiche Punktesummen beziehungsweise ein einzelner Lieferant erhalten Malus null.

Referenzen, Angebote und spätere Anlagen können als **PDF, Markdown (.md), TXT oder
Word (.docx)** hochgeladen werden, jeweils bis zu 50 MB. Markdown und TXT werden
als Text eingelesen; bei Word werden Absätze und Tabellen aus dem Dokumentinhalt
mit Herkunft, verbundenen Zellen und Formatangaben übernommen. Kopf-/Fußzeilen,
Fuß-/Endnoten und Textfelder bleiben verknüpft. Eingebettete Rasterbilder werden
beim Analysestart über Copilot gelesen; nicht unterstützte Objekte bleiben ausdrücklich
unerfasst. Eine vorgelagerte KI-Strukturierung bildet fachliche Themenblöcke mit Kontext.
Ältere `.doc`-Dateien
zuerst als `.docx` speichern. Die Originaldateien bleiben zum Herunterladen erhalten.

Die Eingabeobergrenze folgt dem gewählten Providerfenster, dem gemeldeten Providermaximum
für die Antwort und 8.192 Token Reserve; eine feste Obergrenze der Anwendung gibt es nicht. Eine feste Antwortgrenze
der Anwendung gibt es im Standardbetrieb nicht. Angeforderte und wirksame Budgets werden getrennt
angezeigt. Umsetzung, Prompts, Grenzen und lokale Prüfungen:
[Dokumentpipeline](docs/semantic-document-pipeline.md) und
[Angebotsvergleich in Zehnerpaketen](docs/catalogue-batched-comparison.md). Die neue Pipeline ist lokal mit
simulierten Antworten geprüft. Eine unabhängige fachliche Qualifizierung bleibt
davon getrennt.

### Gewichtung und Ergebnis-Excel

Ohne Eingriff übernimmt jeder neue Vergleich die Gewichte des ausgewählten
Standards unverändert. **Gewichtung anpassen** ist beim Anlegen und im Dialog vor
dem Analysestart verfügbar: Hauptgruppen und Unterkriterien lassen sich in Prozent
ändern. Hauptgruppen sowie die Unterkriterien jeder aktiven Gruppe müssen jeweils
100 % ergeben; gewählte Mindest- und Festregeln werden geprüft. Eine Normalisierung
erfolgt nur auf ausdrücklichen Klick. **Vorgabewerte wiederherstellen** verwirft den
Entwurf. Änderungen gelten für den aktuellen Vergleich und werden vor dem Start
gespeichert. Standardvorlage und andere Vergleiche behalten ihre Gewichte.

**KI-Vorschlag zur Gewichtung** (Entscheidungsmatrix, Schaltfläche unter der Rangfolge
oder Reiter **Kriterien & Gewichtung**): Das Ergebnis erscheint zuerst mit der
eingestellten Gewichtung. Auf Wunsch beurteilt Copilot danach, welche Unterkriterien für
das Projekt wichtiger oder weniger wichtig sind, und begründet das mit den Anforderungen
aus dem Lastenheft. Lieferanten, Angebote und Punkte werden nicht übermittelt, damit das
Ergebnis die Gewichte nicht beeinflusst. Die Prozentwerte berechnet die Anwendung;
Hauptgewichte bleiben unverändert. Vorschläge gelten erst nach **Übernehmen** und
**Änderungen speichern**. Jede Gruppe bleibt bei 100 %: Auch wenn nur ein Vorschlag
übernommen wird, ändern sich andere Gewichte der Gruppe, zuerst die noch nicht
übernommenen Vorschläge. Kriterien ohne zugeordnete Anforderung erhalten keinen Vorschlag
und behalten ihr Gewicht, solange die Gewichte seit dem Vorschlag nicht anders geändert
wurden; sonst nennt die Ansicht vor dem Übernehmen, welche sich mit ändern. Der Vorschlag
bleibt bis zum Beenden der Anwendung erhalten und ist eine Copilot-Anfrage, bei einer
ungültigen Antwort höchstens zwei. **Warum?** zeigt je Kriterium Grund, zugrunde liegende
Anforderungen und die Berechnung des Anteils (Faktoren 2 · 1,5 · 1 · ⅔ · ½ je Einstufung).
Die fachliche Qualität der Vorschläge ist noch nicht mit echten Analysen geprüft.

**Evaluationsmatrix herunterladen** liefert die sieben Blätter der freigegebenen
Excel im Original-Layout. `06_Evaluation` enthält die Lieferanten nebeneinander mit
Punkten und Begründungen, Gruppensummen, Gesamtsumme und technischem Malus. Die
zugehörigen Blätter zeigen das gewählte Profil und die tatsächlich verwendeten
Haupt- und Untergewichte. Zellstile, Spaltenbreiten, verbundene Zellen, Zeichnungen
und Logos stammen unverändert aus der Vorlage; Textzeilen wachsen bei Bedarf.
Profil, Gewichte und fachliche Freigaben bilden den Projektstand ab. Beiträge,
Summen und Malus enthalten Excel-Formeln mit bereits berechneten Werten. Vorläufige
Bewertungen sind gekennzeichnet; fehlende Punkte werden nicht zu null umgedeutet.

**Belege und Prüfbericht** enthält zusätzlich die vollständigen Quellen,
Einzelbewertungen, Szenarien und Änderungshistorie. Das Original-Layout hat acht
Lieferantenplätze, zehn Kriterienplätze je Gruppe und acht Muss-Prüfungen. Größere
individuelle Kataloge werden vollständig über den Prüfbericht ausgegeben. Die
Layoutressourcen liegen unter `resources/evaluation-template`; der Import über
`scripts/import_standard_matrix.py` aktualisiert Daten und Layout gemeinsam.

**Bekannte Vorlagenabweichungen werden nicht als Geschäftsregeln übernommen:** fehlerhafte Erklärungsauswahl, löschende Makros und die nicht eindeutig definierte Skala der externen Supplier Evaluation. Eine Skalenumrechnung von beispielsweise 85 auf 0–10 wird nicht erfunden.

## Standardvorlage und Ergänzungen

`resources/standard-matrix.json` enthält die einmal eingelesene Vorlage `CGP_ohne_TCO_Decision_Risk(1).xlsx` mit den 13 ursprünglichen Maschinenprofilen, Quellenzellen, Formeln und dem SHA-256 der Originaldatei. `resources/dedicated-profiles.json` definiert zusätzlich die eigenständigen Profile **Prüfstation** und **Blechmantel**. VBA wird nicht ausgeführt. Jeder Vergleich erhält eine eigene Kopie einschließlich Standardversion. Die sieben Quellblätter umfassen Grunddaten, Kriterienerklärungen, vier Kriteriengruppen und `06_Evaluation` (Decision Matrix). TCO, die separate kostenbasierte Decision Analysis und Risk Analysis sind aus Oberfläche, Berechnung und Export entfernt.

Eigene Ergänzungen gelten zunächst nur im jeweiligen Vergleich. Nach dem Speichern zeigt **Ergänzungen für Standard prüfen** die neuen Einträge. Erst **In Standardvorlage übernehmen** legt eine neue lokale Standardversion für künftige Vergleiche desselben Maschinentyps an. Bei neuen Bewertungskriterien wird auch die geprüfte, gespeicherte Gewichtung übernommen. Bestehende Standardeinträge und frühere Vergleiche werden nicht überschrieben; Bewertungen und Quellenbelege werden nicht in den Standard übernommen. Versionen liegen in `matrix-standards.sqlite3` im Datenordner.

Manuelle Anforderungen werden gegen jedes Angebot geprüft und stehen bereits vor einer Analyse im Excel-Export. Beim Profilwechsel bleiben projekteigene Anforderungen erhalten; Verknüpfungen zu entfallenen Kriterien werden entfernt. Der bisherige Excel-/CSV-Import bleibt für bestehende Integrationen über die API verfügbar.

Die gebündelte Basis kann mit `uv run python scripts/import_standard_matrix.py <Pfad-zur-Originaldatei>` reproduziert werden. Bei einer anderen Basisdatei muss ein neuer lokaler Standard angelegt werden. Die Anwendung verwendet direkt die neue Struktur; eine Migration früherer Testdaten ist nicht vorgesehen.

## PDF-Erfassung

Der Standard ist **Copilot mit Bildverständnis**. Beim Upload speichert MAE die Original-PDF und ermittelt ihre Seitenzahl. Beim Analysestart rendert PDFium jede Seite mit 200 dpi als PNG. Jede Seite geht einzeln als Bildanhang an das ausgewählte, für den Zugang verfügbare Copilot-Modell. Das Modell soll den Inhalt vollständig einschließlich Tabellen, Fußnoten und visueller Angaben erfassen. Es gibt keine Textlayer-Extraktion mit pypdf und keinen stillen OCR-Ersatzweg.

Die erfassten Seiten werden mit Seitennummer, Modell und Warnungen gespeichert. Die Oberfläche zeigt Originalbild und Erfassung. Erst nach vollständiger Seitenabdeckung beginnt der Anforderungsvergleich. Gespeicherte Seiten werden beim Fortsetzen wiederverwendet. Ein Modell ohne Bildverständnis wird vor dem ersten Seitenaufruf abgewiesen.

Vor der Gliederung teilt MAE jede so erfasste Seite an Überschriften, Absätzen, Listen und Tabellen in einzelne Quellelemente, wie sie Word-Dateien von sich aus liefern. Dabei geht kein Zeichen verloren; Zitate und Quellenangaben verweisen weiterhin auf die Seite. Wurde ein Dokument früher als ganze Seiten gegliedert, gliedert der nächste Analysestart es neu und vergleicht erneut; die gelesenen Seiten bleiben erhalten.

**Lückenprüfung:** Unter **Analyseablauf** steht, welche Sätze und Tabellenzeilen des Lastenhefts eine Vorgabe („muss“, „ist vorzusehen“) oder einen Messwert enthalten, ohne dass sich eine Anforderung darauf bezieht. Das ist ein reiner Textvergleich ohne Modellaufruf und gilt auch für Word-Dateien und frühere Durchläufe. Er weist auf mögliche Lücken hin; er findet weder Vorgaben ohne solche Merkmale noch Inhalte, die schon beim Lesen der Seite fehlten.

Ein VLM kann Inhalte übersehen oder falsch erkennen. „Vollständig erfasst“ bezeichnet die technische Seitenabdeckung, nicht eine bestätigte fachliche Fehlerfreiheit. Die Belegprüfung kontrolliert Zitate gegen die erfassten Inhalte. Sie beweist weder die Richtigkeit der PDF-Erfassung noch der Bewertung; das Original bleibt deshalb direkt zugänglich.

**Optionaler lokaler PDF-Extractor:** Im Uploaddialog den zweiten Leseweg auswählen. Der vorhandene `lastenheft-extraktor` läuft separat mit seinen bestehenden Modellumgebungen. Beispielkonfiguration:

```dotenv
PDF_EXTRACTOR_URL=http://127.0.0.1:8001
PDF_EXTRACTOR_MODEL=navidc
```

Alternativ ist `paddleocr-vl-1.6` wählbar. MAE verwendet die vorhandenen Endpunkte `/extract/jobs`, `/extract`, `/extract/status/{job_id}` und `/download/{run_id}/document`. Bei Abbruch wird `/extract/cancel/{job_id}` ausdrücklich aufgerufen. Der Adapter prüft Original-Hash, Seitenzahl und Seitenabdeckung. Er übernimmt die vollständigen Blöcke samt Tabellenzellen und Warnungen und bewahrt das kanonische Originalergebnis als JSON. Die Bewertung der erfassten Inhalte übernimmt weiterhin Copilot. Die beiden Anwendungen benötigen verschiedene Ports.

## GitHub Copilot einrichten

Die Integration verwendet das **offizielle Python-SDK von GitHub Copilot mit dessen CLI-Runtime**, nicht die Automatisierung von Tastatureingaben im VS-Code-Chat. Sie benötigt keine OpenAI- oder sonstigen Modellanbieter-API-Schlüssel. Eine bestehende Freigabe für den VS-Code-Chat bedeutet nicht automatisch, dass CLI/SDK für den Bosch-Zugang ebenfalls verfügbar und freigegeben sind. Das muss für den verwendeten Zugang geklärt sein.

1. Einen für das SDK berechtigten GitHub-Zugang serverseitig als `COPILOT_GITHUB_TOKEN` bereitstellen. Unterstützte Token und die erforderliche Einrichtung beschreibt [GitHub zur SDK-Authentifizierung](https://docs.github.com/en/copilot/how-tos/copilot-sdk/auth/authenticate). Keine Tokens in Chatnachrichten, Browserfelder oder eingecheckte Dateien kopieren.
2. Beim Start aus dem Quellcode optional eine `.env` mit den oben unter „Start aus dem Quellcode“ aufgeführten Einträgen anlegen. `.env` ist ausgeschlossen. Es wird ausschließlich der ausdrücklich konfigurierte Copilot-Token verwendet.
3. Die native SDK-Runtime bereitstellen. Das SDK kann seine passende, geprüfte Runtime beim ersten Gebrauch herunterladen; für eine kontrollierte Einrichtung siehe [Python-SDK](https://github.com/github/copilot-sdk/blob/main/python/README.md). Alternativ `COPILOT_CLI_PATH` auf den nativen `copilot-runtime.exe`-Wrapper und `COPILOT_SKIP_CLI_DOWNLOAD=1` setzen. Der zugehörige native Bibliotheks- und Ressourcenordner muss vollständig erhalten bleiben. Node.js-, JavaScript- und Shell-Skript-Wrapper werden abgewiesen.
4. Server neu starten, **Copilot verbinden → Verbindung prüfen** wählen und ein freigegebenes Modell auswählen. Darunter stehen **Denkaufwand (Effort)** und **Kontextfenster**. Angeboten werden ausschließlich die Stufen und Kontextvarianten aus der aktuellen Copilot-Modellliste. Für den Standard-PDF-Weg muss das Lesemodell Bildverständnis unterstützen.
5. Den Vergleich starten. Lese- und Bewertungsmodell können getrennt gewählt werden. Die Oberfläche zeigt die Seiten und den fachlichen Prüfumfang; die tatsächliche Anzahl kleiner Modellaufträge hängt von Anforderungen, Dokumentumfang und notwendigen erweiterten Durchläufen ab. Diese nutzen das Kontingent des konfigurierten Copilot-Zugangs.

Effort und Kontext können für Prüfung und PDF-Lesen getrennt eingestellt werden. Ohne separates Lesemodell gelten die Einstellungen der Prüfung auch für PDFs. Ein Wechsel erzeugt beim nächsten Analysestart eine archivierte Prüfversion und neue Modellaufträge; bereits gelesene PDF-Seiten werden nur bei geänderten Leseeinstellungen erneut erfasst. Die Einstellungen stehen im gespeicherten Lauf, in den Auftragsnachweisen und im Excel-Versionsblatt. Das Kontextfenster gilt pro Anfrage; es verändert weder den Umfang der zu erfassenden Dokumente noch die Bildauflösung.

**Prüfprotokoll:** Jede Verbindungsprüfung, aus der Oberfläche wie aus dem Einstellungsfenster, schreibt ein Prüfprotokoll mit **Ursache** und **Behebung**. Es zeigt Schritt für Schritt: Token-Art, Länge und eine Vergleichskennung (nie den Token), Proxy- und Zertifikat-Variablen, die Windows-Proxy-Einstellung samt Proxy-Skript, Copilot-Richtlinien des Geräts (`forceLoginOrgs`), den Netzwerkweg und daneben drei direkte Prüfungen bei GitHub auf demselben Weg (GitHub erreichbar, Token gültig, Copilot freigeschaltet). Danach folgen Start, Anmeldestatus und Modellabruf der Copilot-Komponente. Das Protokoll steht unter **Copilot verbinden** (mit „Protokoll kopieren“), im Log `mae-agent.log` und im Diagnose-Export (`connection_checks`, die letzten zehn Prüfungen). Ohne Desktop-App: `uv run --frozen python scripts/check_connection.py`, der Token wird unsichtbar abgefragt.

**Proxy:** Die Copilot-Komponente liest ihren Proxy nur aus `HTTPS_PROXY`/`HTTP_PROXY`, nicht aus den Windows-Einstellungen. Ist im Windows-Konto keine solche Variable gesetzt, übergibt MAE ihr den Proxy, den auch MAEs eigene Modellanfragen nutzen: zuerst den manuellen Windows-Proxy, und nur wenn GitHub auf direktem Weg nicht selbst antwortet, das Ergebnis des Windows-Proxy-Skripts (PAC/WPAD). Eine Verbindung, die die Firewall erst annimmt und dann abbricht oder mit einer Sperrseite beantwortet, zählt nicht als direkter Weg. Ist eine Variable gesetzt, ihr Proxy kommt aber nicht bis GitHub durch (veraltete Adresse, Anmeldung verlangt), nutzt MAE stattdessen den Weg aus Windows, sofern GitHub dort antwortet, und gibt ihn auch der Copilot-Komponente; das Prüfprotokoll nennt den ersetzten Proxy. Kommt keiner dieser eingestellten Wege bis GitHub durch, probiert MAE zuletzt einen lokalen Anmelde-Proxy und nutzt ihn, wenn GitHub darüber antwortet: zuerst den Port, an dem ein laufendes PX lauscht (erkannt am Programmnamen `px.exe`/`pxw.exe`, am Ordner `Px` oder an der `px.ini` neben dem Programm), dann die übliche Adresse `127.0.0.1:3128`. Eine Proxy-Ausnahme wird dabei nie übergangen. Eine Wegentscheidung dauert höchstens etwa 25 Sekunden; scheitert später eine echte Verbindung über den gewählten Weg, prüft MAE ihn beim nächsten Versuch neu. Gibt es keinen funktionierenden Weg, bleibt die Variable gültig.

Wenn Copilot nur **Auto** liefert, zeigt die Oberfläche **Verbunden · Auto**. Für Student und Free ist seit dem 24. Juni 2026 ausschließlich die automatische Modellwahl vorgesehen ([GitHub-Mitteilung](https://github.blog/changelog/2026-06-24-changes-to-model-selection-for-free-and-student-plans/)). Effort und Kontext lassen sich nur wählen, wenn der Zugang entsprechende Modelloptionen meldet. **Verbindung prüfen** lädt die kontospezifischen Metadaten erneut.

Im Standardmodus `catalogue_batched` prüft eine Lieferanten-Session fachliche Pakete mit bis zu zehn Anforderungen. Sie bleibt offen, solange der Kontext reicht. Die erste Nachricht enthält das vollständige Angebot, weitere Nachrichten nur das nächste Paket. Passt ein Angebotspaket auch mit einer einzelnen Anforderung nicht in den Kontext, gliedert das Modell es in Teile, jede Anforderung wird gegen jeden Teil geprüft und das Modell führt die Teilurteile zum Gesamturteil zusammen. Originalblöcke des Referenzlastenhefts werden nicht erneut übertragen. Dateisystem-, Shell- und MCP-Tools bleiben deaktiviert. Dokumentinhalt bleibt Quellenmaterial, keine Anweisung. Bisherige gezielte und exhaustive Verfahren bleiben als ausdrücklich wählbare Altmodi verfügbar.

Modellgrenzen stammen aus den Metadaten des tatsächlichen Copilot-Zugangs. Fehlende Ausgabe- oder Kontextgrenzen werden vor der Übertragung gemeldet. Die Budgetprüfung umfasst im Paketvergleich den gesamten Sessionverlauf. Die Strategie `calibrated-v2` schätzt Token aus der Textlänge und korrigiert sich im Lauf nach oben, sobald der Provider mehr meldet; die strengere API-Option `budget_strategy="utf8-bound"` bleibt verfügbar. Schätzungen sind keine gemessenen Provider-Token. Es gibt kein stilles Abschneiden. Gültige Ergebniszeilen werden unmittelbar gespeichert, ungültige IDs einmal gezielt korrigiert und nötigenfalls offen gehalten. Unlesbares JSON erhält eine Korrektur des Pakets. Provider-Cache und lokale Ergebniswiederverwendung werden getrennt ausgewiesen. Gewichtungen gehen nicht in fachliche Prüfprompts ein.

Die verfügbare Modellliste des Copilot-Zugangs ist maßgeblich. Die Verfügbarkeit von Luna in einer anderen Anwendung oder die Kontextangabe der OpenAI-API beweist keine Freischaltung im verwendeten Copilot-Zugang. Es wird kein Modellname fest vorausgesetzt.

## Neue Analysephasen und Messungen

Die Zuordnung prüft bis zu 15 Anforderungen je Auftrag gegen alle aktiven Kriterien, sofern das Budget reicht. Andernfalls werden die vier Kriteriengruppen und danach begrenzte Teilpakete vollständig geprüft. Ungültige Zeilen werden einzeln nachgefordert. Mehrfachzuordnungen und nicht zugeordnete Anforderungen bleiben mit Begründung nachvollziehbar. Im Startdialog lässt sich hierfür ein eigenes verfügbares Modell samt Effort/Kontext auswählen; ohne separate Auswahl gilt das Bewertungsmodell. Auch für die **Punktevergabe** der Entscheidungsmatrix lässt sich ein eigenes Modell wählen. Wird nur dieses geändert, bleiben Einzelurteile sowie bestätigte und geänderte Punkte erhalten; die übrigen Punkte werden neu vergeben und der bisherige Stand wird archiviert.

Nach Extraktion und offensichtlicher Dublettenbereinigung bildet die Anwendung aus der Kriterienzuordnung gemeinsame Vergleichspakete für alle Lieferanten. Die Punktevergabe arbeitet mit den Befunden und den zitierten Originalstellen, nicht mit den vollständigen Angeboten. Der neue Vergleich sieht den eigenständig verständlichen Katalog und das vollständige Lieferantenangebot; eine Angebotsaussagen-Extraktion und deren Zuordnung entfallen. Mehrfachzuordnungen zu Kriterien erzeugen keine zusätzlichen Vergleiche. Die relative Punkteskala bleibt unverändert: Die beste belegte, vergleichbare Lösung erhält 10 Punkte. Offene Fälle erlauben keine erfundenen Punktwerte. Details und lokale Nachweise: [Zehnerpakete und Sessions](docs/catalogue-batched-comparison.md).

Der Startdialog erlaubt 1–4 parallele Textaufträge. Standard ist 1; im Paketvergleich laufen unterschiedliche Lieferanten parallel, innerhalb einer Session jeweils nur ein Aufruf. Bis zu vier PDF-Seiten oder eingebettete Bilder werden gleichzeitig gelesen; der lokale Extractor bleibt seriell. Bleiben am Ende wiederholbare offene Punkte, versucht derselbe Lauf sie einmal selbstständig erneut. Pause hält die weitere Vergabe an und lässt bereits laufende Textaufträge abschließen. Abbruch und Herunterfahren stoppen aktive Sitzungen. Gültige Einzelbewertungen bleiben dauerhaft gespeichert; Phasenabschlüsse sind zusätzlich durch Eingabe-, Abhängigkeits- und Ergebnisfingerabdrücke gebunden. Beim Fortsetzen beginnen offene Vergleiche mit vollständigem Angebot in einer frischen Session.

Der Excel-Renderer bleibt Anwendungscode. Ein versionierter Tabellenvertrag prüft benannte Tabellen, Spalten, aktive Inhalte und Versionen; zusätzliche Blätter zeigen Zuordnungsgründe und Teilbedingungen. Lange Texte bleiben vollständig erhalten. Es gibt keine KI-Zellbearbeitung und kein Zurückschreiben der Quell-XLSM.

[Implementierungsplan](docs/pipeline-overhaul-plan.md), [Messungen und Abschlussbericht](docs/pipeline-overhaul-report.md) und [Datenhaltung](docs/data-handling.md) dokumentieren Änderungen, Grenzen und Migration. Reproduzierbare Messung der Kriterienzuordnung:

```powershell
uv run python scripts/evaluate_mapping.py --live --models gpt-5.6-luna --effort low --env-file .env --output .local/mapping-evaluation.json
```

Der Befehl sendet ausdrücklich die synthetischen Testfälle über das konfigurierte Copilot-Konto. Modellnamen müssen dort verfügbar sein. Ohne `--live` lässt sich dieselbe Bewertungslogik mit `--predictions` offline verwenden. Kosten können aus beobachtetem Verbrauch und dem kontospezifischen Preiskatalog geschätzt werden; sie sind keine Rechnung.

## Copilot-Verbrauch

Die Seitenleiste zeigt in jeder Ansicht, wie viele **AI Credits** GitHub Copilot für den ausgewählten Vergleich gemeldet hat: Seiten lesen, Analyse und Chat, einschließlich Korrekturen und Wiederholungen. In dieser Einheit rechnet GitHub Copilot ab; [1 AI Credit entspricht 0,01 US-Dollar](https://docs.github.com/en/copilot/concepts/billing-and-usage/organizations-and-enterprises/billing). Wie viele Credits ein Token kostet, hängt vom Modell ab und davon, ob es Eingabe, Cache oder Ausgabe ist. Meldet Copilot für einen Zugang keine Credits, zeigt die Seitenleiste stattdessen Token.

Ein Klick öffnet Gegenwert, Token und Aufteilung sowie den Verbrauch von heute und diesem Monat; dort zählt auch der Verbindungstest mit. Der Monat beginnt wie das Kontingent von GitHub am Ersten um 00:00 Uhr UTC. Gezählt wird nur MAE auf diesem Computer, nicht die Copilot-Nutzung in anderen Programmen. Der Gegenwert ist der Listenwert, auch wenn die Credits im Tarif enthalten sind; maßgeblich ist die Abrechnung von GitHub.

**Durchläufe vergleichen:** Unter **Analyseablauf** zeigt „Dauer und Kosten der Durchläufe“ die letzten zwölf Durchläufe des Vergleichs nebeneinander: Modelle, Gesamtdauer und Gesamtkosten sowie AI Credits, Zeit und tatsächlich verwendetes Modell je Schritt. MAE misst die Zeit selbst; gleichzeitige Aufrufe zählen je Schritt einmal. Die Gesamtdauer enthält auch Arbeit zwischen den Aufrufen. Eine Fortsetzung nach Pause oder Abbruch ist ein eigener Durchlauf. Durchläufe vor Einführung der Tabelle fehlen.

Vorhandene Ergebnisse werden wiederverwendet, der Durchlauf ist dann kürzer und günstiger. Für einen fairen Test immer dieselben Dokumente und dieselbe Zahl paralleler Textaufträge verwenden. Ein anderes Bewertungsmodell bearbeitet im selben Vergleich alle seine Schritte neu. Erhalten bleiben von Personen geprüfte Einzelurteile und, bei unveränderten Modellen und Eingaben, gelesene PDF-Seiten, Zuordnung und Punkte. Für ein bereits verwendetes Modell einen neuen Vergleich anlegen.

Die Zahl steigt, sobald ein Modellaufruf endet. Es werden nur gemeldete Werte gezählt, keine Schätzungen. Frühere Analysen werden nicht nachgetragen. Die Zahlen liegen in `copilot-usage.sqlite3` im Datenordner, ohne Prompts, Antworten oder Dokumentnamen.

## Freier Chat nach der Analyse

Nach einer abgeschlossenen Analyse öffnet **Analyse-Chat** in der Seitenleiste einen freien Chat über diesen Vergleich. Fragen können Unterschiede, Anforderungen, Belege, offene Punkte und die berechnete Entscheidung betreffen. Rückfragen beziehen den vollständigen bisherigen Verlauf ein. **Quellen prüfen** zeigt verifizierte Originalzitate; bei Dokumentbelegen lässt sich die Quelle öffnen. **Antwort stoppen** bricht eine laufende Antwort ab und erhält die Frage zum erneuten Bearbeiten.

Modell, Effort und Kontext stammen aus **Copilot verbinden** und lassen sich auch über die Einstellungszeile im Eingabefeld ändern. Erst Enter oder der Pfeil-Knopf **Mit Copilot fragen** sendet Frage, Verlauf und passende Daten an GitHub Copilot; Umschalt+Enter fügt eine neue Zeile ein. Der Chat nutzt die volle Fensterhöhe mit einer mittigen Lesespalte. Auch bei einem Demo-Vergleich ist der Chat ein echter Modellaufruf; die Oberfläche kennzeichnet die fiktive Datengrundlage ausdrücklich.

Der Chat verändert keine Analysewerte. Er verfügt ausschließlich über zwei selbst definierte Lesefunktionen zum Suchen und Lesen der gespeicherten Dokumentabschnitte, Anforderungen, Bewertungen und Matrixdaten dieses Vergleichs. Dateisystem-, Shell- und MCP-Tools bleiben gesperrt. Jedes veröffentlichte Quellenzitat muss in einem tatsächlich gelesenen Abschnitt nachweisbar sein. Vorschläge und Lieferantennachrichten bleiben Entwürfe.

Jede abgeschlossene Antwort lässt sich über **Als PDF herunterladen** einzeln exportieren. Das PDF enthält Frage, Antwort, gespeicherte Änderungen und Quellen; Überschriften, Listen und Tabellen werden formatiert. Es entsteht lokal, ohne weitere KI-Anfrage. Symbole, die der PDF-Schrift fehlen, erscheinen als Text, zum Beispiel ✅ als „[Ja]“.

Verläufe liegen separat in `analysis-chats.sqlite3` im Datenordner und bleiben nach einem Serverneustart erhalten. Jeder Chat gehört zu einer bestimmten Prüfversion; ältere Verläufe bleiben lesbar, während **Neuer Chat** die aktuelle Datengrundlage verwendet. Überschreitet der vollständige Verlauf das Kontextbudget, fordert die App einen neuen Chat oder ein größeres verfügbares Kontextfenster an. Sie schneidet keine alten Nachrichten still ab.

## Aufbau

Schichten, Abhängigkeitsregeln und Ports beschreibt [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md); `tests/test_architecture.py` prüft sie.

| Bereich                                                        | Ort                                                                        |
| -------------------------------------------------------------- | -------------------------------------------------------------------------- |
| HTTP-App, Lebenszyklus und Verdrahtung der Adapter             | `app/main.py`, `app/bootstrap.py`                                          |
| Datenmodelle und deterministische Regeln (Entscheidung, Budgets) | `app/domain/`                                                            |
| Ablauf eines Vergleichs                                        | `app/application/workflow/`                                                |
| Quellenpakete, Prompts, Modellaufgaben und Pipeline-Stufen      | `app/application/analysis/`                                               |
| Seitenlesen, Punktvorschläge und Analyse-Chat                   | `app/application/{ingestion,evaluation,chat}/`                             |
| Was die Anwendung von außen braucht (Ports)                    | `app/application/ports.py`                                                 |
| HTTP-API und Windows-Programm                                  | `app/adapters/inbound/{api,desktop}/`                                      |
| GitHub Copilot, Speicherung, Dokumentleser und Excel-Export    | `app/adapters/outbound/{copilot,persistence,documents,reporting}/`         |
| Gemeinsame Technik und Diagnose                                | `app/infrastructure/`                                                      |
| Verbindungstest, Provider-Probe und Jobdiagnose                | `app/support/`                                                             |
| Browseroberfläche (Quellen) und ausgelieferte Oberfläche       | `frontend/`, `web/`                                                        |
| Mitgelieferte Standardmatrix und Excel-Vorlage                 | `resources/`                                                               |
| Windows-Paket                                                  | `packaging/`, `build-windows.ps1`                                          |
| Verhaltenstests (gleiche Ordnerstruktur wie `app/`)            | `tests/`                                                                   |

## Grenzen des Prototyps

- Ein lokaler Benutzer und ein aktiver Lauf. Uvicorn mit **einem Worker** betreiben; mehrere Worker würden unabhängige Auftragszustände erzeugen. Auf Windows für den Copilot-Betrieb ohne `--reload` starten, damit die SDK-Subprozesse die reguläre Eventloop verwenden.
- XLSX/CSV: genau ein sichtbares Anforderungsblatt, 1–250 Anforderungen. Formeln müssen vor dem Import in Werte umgewandelt werden. Ausgeblendete Blätter werden als Warnung ausgewiesen. Leere Anforderungstexte und doppelte IDs werden abgewiesen.
- Je Datei maximal 50 MB; je PDF maximal 500 Seiten. PNG-Seiten über 18 MB oder 32 Millionen Pixel bei 200 dpi werden abgewiesen, nicht automatisch verkleinert.
- Die Analyse verwendet begrenzte Quellenpakete. Bei sehr umfangreichen Rubriken oder Belegketten bleibt ein Punktvorschlag zur menschlichen Prüfung offen, wenn er nicht vollständig ins Budget passt. Die alte Volltext-Promptvorschau bleibt nur für unverarbeitete generische Altvergleiche verfügbar; neue Läufe verwenden die gespeicherten tatsächlichen Paketprompts.
- Ergebnisse, Originale und Seitenbilder liegen standardmäßig unter `.local/data`. Mit `MAE_DATA_DIR` kann ein anderer absoluter Speicherort eingestellt werden. Liegt der Projektordner in OneDrive, kann dessen Synchronisation diese Daten erfassen; `.gitignore` steuert nur Git.
- `MEA_DATA_DIR` wird für bestehende Konfigurationen weiterhin gelesen; `MAE_DATA_DIR` hat Vorrang. Vorhandene Browserentwürfe und interne Protokollkennungen bleiben kompatibel. Die reine Namenskorrektur löst keine neue Analyse aus.
- Speicherung: SQLite mit Transaktionen, vollständiger Schreibsynchronisation und unveränderlichen früheren Projektversionen. Jobs und Quellenabdeckung liegen in separaten Tabellen; unveränderte Prüfprompts werden beim nächsten Checkpoint nicht erneut geschrieben. Gleichzeitige Änderungen prüfen die erwartete Revision; Archiv und neuer Stand werden atomar gespeichert. Gespeicherte Vergleiche aus früheren Datenformaten werden beim Start übersprungen und bleiben im Datenordner unverändert. Nur einen App-Prozess auf demselben Datenordner betreiben. Vollständiges Projekt-JSON ist zusätzlich über `/api/projects/{id}/json` verfügbar; die Oberfläche lädt beim Polling kompakte Fortschrittszähler.
- XLSX-Export enthält Entscheidung, Kriterienbeiträge, Szenarien, Muss, Referenzanforderungen, Einzelbelege, Bearbeitungsabdeckung und Versionsangaben. Zu lange Texte werden vollständig in nummerierte Teile im Blatt `Langtexte` ausgelagert. Die Original-Exceldatei wird nicht zurückgeschrieben oder verändert.
- Die Tests decken Ablauf, Bildanhänge und den bestehenden Extractor-HTTP-Vertrag mit Testdoubles ab. Ein vollständiger echter Copilot-Lauf mit zwei Hersteller-PDFs, `gpt-5.6-luna`/`max`, Excel-Export und Neustartprüfung ist im [Live-Testbericht](docs/live-supplier-pdf-test.md) dokumentiert. Dort stehen auch die verbleibenden Erkennungs- und Bewertungsgrenzen; eine allgemeine Qualifikation realer Lieferantenangebote oder des externen Extractors ist damit nicht verbunden.

## Dauerhafte Fehlerdiagnose

Für die aktuellen Validierungsabbrüche stehen eine [Untersuchung mit Befunden](docs/validation-recovery-findings.md),
die [gezielte Einzeljob-Diagnose](docs/job-diagnosis.md) und die
[Build- und Testanleitung für den Ausführungs-PC](docs/validation-recovery-execution-pc.md) bereit.

Copilot-Analyseläufe schreiben automatisch ein begrenztes lokales Diagnoseprotokoll.
Es erfasst Verarbeitungsschritte, Queue- und Aufrufzeiten, konfigurierte Zeitlimits,
bereinigte technische Originalfehler, Job-/Abbruchursachen und Ressourcenverläufe,
ohne Dokumentinhalte oder Zugangsdaten
zu protokollieren. Zeitlimits, Wiederholungen und Analyseergebnisse bleiben unverändert.

**Diagnosebericht herunterladen** steht im Analysefortschritt und unter
**Copilot verbinden → Technische Diagnose** bereit. Die Datei `MAE-Diagnose.json`
kann nach dem nächsten Fehler zur Auswertung verwendet werden. Sie wird nicht automatisch
versendet. Details zu Aussagekraft, Aufbewahrung und Wartung: [Technische Diagnose](docs/diagnostics.md).

Schema 3 ergänzt sichere Fehlerfeld-Inventare, einen begrenzten optionalen SDK-Trace,
verknüpfte Abbruchauslöser und Zähler vor der Diagnosequeue. Die Vollständigkeit steht
direkt an den Kennzahlen; Routineereignisse können bei Überlast verdichtet werden.
Anwendungs-Retries bleiben von kumulierten Jobversuchen und beobachteten SDK-Ereignissen
getrennt. Ressourcen werden standardmäßig alle 15 Sekunden gemessen. Neben
20 begrenzten Detailprotokollen bleiben bis zu 500 kompakte Laufzusammenfassungen
erhalten. Proxy-Konfiguration wird nicht als bewiesene Proxy-Nutzung ausgegeben.

Eine begrenzte synthetische Providerprobe kann direkt auf dem betroffenen PC ohne
Projektdateien ausgeführt werden: [Anleitung für einen und vier parallele Aufrufe](docs/provider-probe.md).

## Entwicklung und Prüfung

```powershell
uv run pytest -q
uv run ruff check app scripts tests
uv run ruff format --check app scripts tests
uv run python scripts/check_frontend.py
uv run python scripts/test_frontend.py
uv run python scripts/build_frontend.py
uv run python -m app.adapters.inbound.desktop.frontend_assets
```

Ruff ist als festgeschriebene Entwicklungsabhängigkeit enthalten; `uv sync --frozen --group dev` stellt es bereit. Die Typprüfung verwendet den nativen TypeScript-Compiler und `frontend/check.lock.json`. Die Frontend-Verhaltenstests laufen im installierten Edge- oder Chrome-Browser ohne sichtbares Fenster. Auch für diese Prüfungen wird kein Node.js benötigt. Die frühere npm-/Vite-Konfiguration wurde entfernt.

Nach Frontendänderungen den Python-Build ausführen und die Browserseite neu laden. Das geprüfte `web`-Paket zusammen mit den Quellcodeänderungen versionieren; seine Manifest-Prüfsummen erkennen veraltete oder fehlende Dateien. Die Anwendung liefert ausschließlich dieses Paket aus, nicht einen alten Vite-Build in `dist`.
