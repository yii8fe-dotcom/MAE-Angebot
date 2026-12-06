"""Changes the analysis chat makes on the user's explicit instruction.

Here the user's word is authoritative, unlike in the autonomous analysis: no quote is
required, and there is no whole-number check, no best-ten check and no confirmation
step. Three things stay honest:
- a change has to trace back to the user's own words in the message being answered,
  so text inside a document (e.g. an offer that asks to be rated "erfüllt") or an
  instruction that was already carried out cannot trigger one;
- an attached quote has to stand in the specification or in that supplier's offer,
  because the app presents evidence as checked wording;
- a change rests on the state the chat knows; if the comparison changed meanwhile,
  the chat first has to look at the new values.
Points stay on the 0–10 scale that the Excel template adds up to 1000.
"""

from pydantic import BaseModel, Field

from app.application.analysis.pipeline.catalogue_comparison import output_receipt, pair_key
from app.application.analysis.retrieval import normalized, review_source_fingerprint
from app.application.workflow.project_changes import editable, record_change
from app.domain.assessment_validation import verified_evidence
from app.domain.matrix_models import ScoreReview
from app.domain.models import LABELS, Evidence, Result, now
from app.domain.requirement_order import find_requirements, short_references

REVIEWER = "Analyse-Chat"
DEFAULT_RATIONALE = "Im Analyse-Chat festgelegt."
STATUS_WORDS = {
    **{key: key for key in LABELS},
    **{label.casefold(): key for key, label in LABELS.items()},
    "teilweise erfüllt": "partial",
    "grün": "fulfilled",
    "gruen": "fulfilled",
    "green": "fulfilled",
    "gelb": "partial",
    "orange": "partial",
    "yellow": "partial",
    "rot": "not_fulfilled",
    "red": "not_fulfilled",
    "grau": "not_evidenced",
    "gray": "not_evidenced",
    "grey": "not_evidenced",
    "lila": "contradictory",
    "violett": "contradictory",
    "purple": "contradictory",
}
QUOTES = str.maketrans({"„": '"', "“": '"', "”": '"', "‚": "'", "‘": "'", "’": "'"})
JUDGMENT = ("status", "rationale", "clarification", "evidence")


class ChangeError(ValueError):
    """A user-readable reason why a change could not be made."""


class OutdatedChange(ChangeError):
    """The comparison changed after the chat last saw it."""


def _inline(schema):
    """The same JSON schema without $ref, for providers that do not resolve references."""
    definitions = schema.pop("$defs", {})

    def resolve(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return resolve(definitions[node["$ref"].rsplit("/", 1)[-1]])
            return {key: resolve(value) for key, value in node.items()}
        if isinstance(node, list):
            return [resolve(value) for value in node]
        return node

    return resolve(schema)


class EvidenceChange(BaseModel):
    source_id: str | None = Field(
        default=None,
        max_length=240,
        description="source_id eines Dokumentausschnitts aus search_analysis",
    )
    document_id: str | None = Field(
        default=None,
        max_length=240,
        description="Statt source_id: document_id und section_id, etwa aus einem früheren before",
    )
    section_id: str | None = Field(default=None, max_length=240)
    quote: str = Field(
        max_length=50000, description="Wörtliche Stelle aus dem Lastenheft oder diesem Angebot"
    )


class ResultChange(BaseModel):
    requirement: str = Field(
        max_length=240, description="Kurzreferenz wie ref-11f3a9 oder ID der Anforderung"
    )
    supplier: str = Field(max_length=200, description="Name oder supplier_id des Lieferanten")
    status: str | None = Field(
        default=None,
        max_length=40,
        description="Erfüllt, Teilweise, Nicht erfüllt, Nicht belegt oder Widersprüchlich; "
        "weglassen behält den Status",
    )
    confirmed: bool | None = Field(
        default=None,
        description="Ob der Status als fachlich bestätigt gilt. Weglassen: ein genannter Status "
        "gilt als bestätigt. false nur zum Rückgängigmachen auf eine KI-Bewertung "
        "(before.confirmed).",
    )
    rationale: str | None = Field(
        default=None, max_length=8000, description="Neue Begründung; weglassen behält die alte"
    )
    clarification: str | None = Field(
        default=None,
        max_length=4000,
        description="Klärungsbedarf; leerer Text entfernt ihn, weglassen behält ihn",
    )
    evidence: list[EvidenceChange] | None = Field(
        default=None,
        description="Optional, ersetzt die bisherigen Belege; [] entfernt sie. "
        "Ein Beleg ist keine Voraussetzung.",
    )


class ScoreChange(BaseModel):
    criterion: str = Field(
        max_length=240, description="Position (z. B. 2.1), Titel oder ID des Kriteriums"
    )
    supplier: str = Field(max_length=200, description="Name oder supplier_id des Lieferanten")
    points: float | None = Field(
        default=None, description="Punkte von 0 bis 10; weglassen behält die Punkte"
    )
    clear_points: bool = Field(default=False, description="true setzt die Punkte wieder auf offen")
    rationale: str | None = Field(
        default=None,
        max_length=8000,
        description="Neue Begründung; leerer Text entfernt sie, weglassen behält sie",
    )


class ChangeRequest(BaseModel):
    instruction: str = Field(
        min_length=1,
        max_length=2000,
        description="Die Anweisung des Nutzers zu dieser Änderung, wörtlich aus der "
        "Nachricht zitiert, die du gerade beantwortest",
    )
    results: list[ResultChange] = Field(
        default_factory=list,
        max_length=200,
        description="Bewertungen je Anforderung und Lieferant (Analyseablauf, Angebotsvergleich)",
    )
    scores: list[ScoreChange] = Field(
        default_factory=list,
        max_length=200,
        description="Punkte und Begründungen der Entscheidungsmatrix je Kriterium und Lieferant",
    )

    @classmethod
    def model_json_schema(cls, *args, **kwargs):
        return _inline(super().model_json_schema(*args, **kwargs))


def _plain(text):
    return normalized(text.translate(QUOTES)).casefold().strip(" .,;:!?\"'")


def instructed(instruction, question):
    """Whether the quoted instruction stands in the user's message being answered."""
    wanted = _plain(instruction)
    return bool(wanted) and wanted in _plain(question)


def _one(found, kind, name):
    if len(found) == 1:
        return found[0]
    if not found:
        raise ChangeError(f"{kind} „{name}“ wurde nicht gefunden.")
    raise ChangeError(f"{kind} „{name}“ ist nicht eindeutig. Bitte genauer angeben.")


def _suppliers(project, name):
    wanted = name.strip().casefold()
    exact = [s for s in project.suppliers if wanted in (s.id.casefold(), s.name.casefold())]
    return exact or [s for s in project.suppliers if wanted and wanted in s.name.casefold()]


def _criterion(matrix, name):
    wanted = name.strip().casefold()
    exact = [
        c
        for c in matrix.criteria
        if wanted
        in (
            c.id.casefold(),
            c.position.casefold(),
            c.title.casefold(),
            f"{c.position} {c.title}".casefold(),
        )
    ]
    # A part of a title only counts when no criterion carries the exact name, so an
    # inactive "Service" never turns into the active "Servicezeiten".
    found = exact or [
        c for c in matrix.criteria if c.active and wanted and wanted in c.title.casefold()
    ]
    criterion = _one(found, "Kriterium", name)
    if not criterion.active:
        raise ChangeError(f"Kriterium „{name}“ ist im gewählten Profil nicht aktiv.")
    return criterion


def _status(word):
    status = STATUS_WORDS.get(word.strip().casefold())
    if status is None:
        raise ChangeError(
            f"Status „{word}“ ist unbekannt. Möglich: " + ", ".join(LABELS.values()) + "."
        )
    return status


def _points(value):
    return "offen" if value is None else f"{value:g}"


def _evidence(project, supplier, items, locate, notes):
    kept = []
    for item in items:
        quote = item.quote.strip()
        if item.source_id:
            place = locate(item.source_id)
        elif item.document_id and item.section_id:
            place = (item.document_id, item.section_id)
        else:
            place = None
        if place is None or not quote:
            notes.append(f"Beleg ohne bekannte Dokumentstelle weggelassen: „{quote[:80]}“.")
            continue
        evidence = Evidence(document_id=place[0], section_id=place[1], quote=quote)
        try:
            verified_evidence([evidence], project, supplier.id)
        except ValueError:
            notes.append(
                "Beleg weggelassen, weil dieser Wortlaut nicht in dem Abschnitt des Lastenhefts "
                f"oder des Angebots von {supplier.name} steht: „{quote[:80]}“."
            )
            continue
        kept.append(evidence)
    return kept


def _change_result(previous, updated, change, references, locate, notes):
    requirement = _one(
        find_requirements(previous.requirements, change.requirement),
        "Anforderung",
        change.requirement,
    )
    supplier = _one(_suppliers(previous, change.supplier), "Lieferant", change.supplier)
    reference = references[requirement.id]
    pair = (requirement.id, supplier.id)
    index = next(
        (i for i, r in enumerate(updated.results) if (r.requirement_id, r.supplier_id) == pair),
        None,
    )
    prior = updated.results[index] if index is not None else None
    named = bool((change.status or "").strip())
    if named:
        status = _status(change.status)
    elif prior:
        status = prior.status
    else:
        raise ChangeError(
            f"{reference} bei {supplier.name} hat noch keine Bewertung. Bitte den Status nennen."
        )
    rationale = (
        (change.rationale or "").strip() or (prior.rationale if prior else "") or DEFAULT_RATIONALE
    )
    if change.clarification is not None:
        clarification = change.clarification.strip()
    else:
        clarification = prior.clarification if prior else ""
    if change.evidence is None:
        evidence = list(prior.evidence) if prior else []
    else:
        evidence = _evidence(previous, supplier, change.evidence, locate, notes)
        if change.evidence and not evidence and prior:
            evidence = list(prior.evidence)
            notes.append("Kein neuer Beleg war verwendbar; die bisherigen Belege bleiben.")
    # Only a status the user names counts as their decision: a confirmed "Nicht erfüllt"
    # on a must requirement excludes the supplier. Editing only the texts of an AI
    # judgment leaves it an AI judgment, and undo may return to one (confirmed=false).
    was_confirmed = bool(prior and prior.reviewed_at)
    if change.confirmed is not None:
        confirmed = change.confirmed
    else:
        confirmed = named or was_confirmed
    values = {
        "status": status,
        "rationale": rationale,
        "clarification": clarification,
        "evidence": [e.model_dump() for e in evidence],
    }
    before = (
        {**prior.model_dump(include=set(JUDGMENT)), "confirmed": was_confirmed} if prior else None
    )
    if before == {**values, "confirmed": confirmed}:
        notes.append(f"{reference} / {supplier.name}: keine Änderung.")
        return None
    if not confirmed:
        notes.append(
            f"{reference} / {supplier.name}: der Status bleibt eine KI-Bewertung. "
            "Zum fachlichen Bestätigen den Status nennen."
        )
    result = Result(
        status=status,
        rationale=rationale,
        evidence=evidence,
        clarification=clarification,
        requirement_id=requirement.id,
        supplier_id=supplier.id,
        mode=prior.mode if prior else "copilot",
        model=prior.model if prior else "human-review",
        prompt_version=prior.prompt_version if prior else "human-review-v1",
        input_fingerprint=prior.input_fingerprint if prior else "",
        review_source_fingerprint=review_source_fingerprint(previous, *pair),
        reviewer=REVIEWER if confirmed else "",
        reviewed_at=now() if confirmed else None,
        # Real partial judgments still describe an unchanged status; the ":whole" copy
        # of the overall judgment would now restate outdated text or evidence.
        condition_results=[
            c for c in prior.condition_results if not c.condition_id.endswith(":whole")
        ]
        if prior and prior.status == status
        else [],
    )
    receipts = updated.analysis.comparison_receipts
    key = pair_key(supplier.id, requirement.id)
    if (
        not confirmed
        and prior
        and key in receipts
        and receipts[key].output_fingerprint == output_receipt(prior)
    ):
        # The next batch comparison keeps an unchanged pair only while the stored
        # judgment matches its receipt; the user's edit becomes that judgment.
        result.output_fingerprint = output_receipt(result)
        receipts[key] = receipts[key].model_copy(
            update={"output_fingerprint": result.output_fingerprint}
        )
    if index is None:
        updated.results.append(result)
    else:
        updated.results[index] = result
    if updated.matrix and (
        prior is None or prior.status != status or before["evidence"] != values["evidence"]
    ):
        # As after a manual review: points that rest on this judgment need a new look.
        affected = set(requirement.criterion_ids)
        for score in updated.matrix.scores:
            if score.criterion_id in affected:
                score.confirmed = False
    if prior is None or prior.status != status:
        summary = f"{LABELS[prior.status] if prior else 'ohne Bewertung'} → {LABELS[status]}"
    elif confirmed and not was_confirmed:
        summary = f"{LABELS[status]} bestätigt"
    elif was_confirmed and not confirmed:
        summary = f"{LABELS[status]}, Bestätigung zurückgenommen"
    else:
        summary = f"{LABELS[status]}, Angaben geändert"
    return {
        "kind": "result",
        "requirement_id": requirement.id,
        "reference": reference,
        "title": requirement.title,
        "supplier_id": supplier.id,
        "supplier": supplier.name,
        "before": before,
        "after": {**values, "confirmed": confirmed},
        "summary": f"{reference} / {supplier.name}: {summary}",
    }


def _change_score(updated, change):
    matrix = updated.matrix
    if matrix is None:
        raise ChangeError("Dieser Vergleich hat keine Entscheidungsmatrix.")
    criterion = _criterion(matrix, change.criterion)
    supplier = _one(_suppliers(updated, change.supplier), "Lieferant", change.supplier)
    label = f"{criterion.position} {criterion.title}".strip()
    if change.points is None and not change.clear_points and change.rationale is None:
        raise ChangeError(f"Für {label} / {supplier.name} wurde keine Änderung angegeben.")
    if change.points is not None and change.clear_points:
        raise ChangeError("Punkte bitte entweder setzen oder leeren, nicht beides.")
    if change.points is not None and not 0 <= change.points <= 10:
        raise ChangeError("Die Punkteskala der Matrix reicht von 0 bis 10.")
    pair = (criterion.id, supplier.id)
    score = next((s for s in matrix.scores if (s.criterion_id, s.supplier_id) == pair), None)
    if score is None:
        score = ScoreReview(supplier_id=supplier.id, criterion_id=criterion.id)
        matrix.scores.append(score)
    before = {"points": score.points, "rationale": score.rationale}
    if change.clear_points:
        score.points = None
    elif change.points is not None:
        score.points = change.points
    if change.rationale is not None:
        score.rationale = change.rationale.strip()
    if score.points is not None and not score.rationale and change.points is not None:
        score.rationale = DEFAULT_RATIONALE
    if change.points is not None or change.clear_points:
        # Points the user set stay when points are assigned again; cleared ones may be
        # assigned anew. Changing only the reason leaves that choice as it was.
        score.manual = score.points is not None
        score.warnings = []
        score.confirmed = score.points is not None and bool(score.rationale)
    # A confirmed cell needs a value and a reason, as every manual matrix save checks.
    score.confirmed = score.confirmed and score.points is not None and bool(score.rationale)
    return {
        "kind": "score",
        "criterion_id": criterion.id,
        "criterion": label,
        "supplier_id": supplier.id,
        "supplier": supplier.name,
        "before": before,
        "after": {"points": score.points, "rationale": score.rationale},
        "summary": f"{label} / {supplier.name}: "
        f"{_points(before['points'])} → {_points(score.points)} Punkte",
    }


def apply_changes(
    store, project_id, request, locate=lambda _source_id: None, expected_revision=None
):
    """Save every requested change as one revision.

    Returns the saved project, a summary per change (before and after, so the chat
    can undo it on request) and notes for the model. `expected_revision` is the
    revision the chat last knew; when the comparison changed since, nothing is saved
    (OutdatedChange), because the request may rest on values that no longer hold.
    """
    if not request.results and not request.scores:
        raise ChangeError("Es wurde keine Änderung angegeben.")
    with store.lock:
        previous = store.get(project_id)
        editable(previous)
        if expected_revision is not None and previous.revision != expected_revision:
            raise OutdatedChange(
                "Der Vergleich wurde seit deinem letzten Stand außerhalb dieses Chats geändert "
                f"(Revision {expected_revision} → {previous.revision}). Nichts gespeichert. "
                "Lies die aktuellen Werte mit read_analysis und ändere dann erneut."
            )
        updated = previous.model_copy(deep=True)
        references = short_references(previous.requirements)
        changes, notes = [], []
        for change in request.results:
            changes.append(_change_result(previous, updated, change, references, locate, notes))
        for change in request.scores:
            changes.append(_change_score(updated, change))
        changes = [c for c in changes if c is not None]
        if not changes:
            raise ChangeError("Nichts geändert. " + " ".join(notes))
        reason = "Analyse-Chat: " + "; ".join(c["summary"] for c in changes)
        saved = record_change(
            store, previous, updated, reason if len(reason) <= 500 else reason[:499] + "…"
        )
    return saved, changes, notes
