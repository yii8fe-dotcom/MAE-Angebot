import asyncio
from typing import Annotated

from fastapi import APIRouter, File, Request, UploadFile
from pydantic import BaseModel

from app.adapters.inbound.api.projects import read_upload
from app.adapters.outbound.documents.matrix_import import create_configuration, import_matrix
from app.adapters.outbound.persistence.matrix_standard import (
    standard_configuration,
    validate_standard_basis,
)
from app.application.workflow.project_changes import (
    editable,
    record_change,
    update_matrix_dependencies,
)
from app.domain.decision import (
    calculate_decision,
    criteria_without_best,
    validate_weights,
    weights_from_pairwise,
)
from app.domain.matrix_models import GROUPS, Criterion, MatrixConfiguration, WeightScenario
from app.domain.matrix_validation import validate_manual_requirements
from app.domain.scoring_defaults import (
    DEFAULT_RUBRIC_VERSION,
    DEFAULT_SCORING_RUBRIC,
    normalize_rubric_provenance,
)

router = APIRouter()


class ProfileRequest(BaseModel):
    profile_id: str


class WeightPreviewRequest(WeightScenario):
    criteria: list[Criterion] | None = None


class StandardPromotionRequest(BaseModel):
    standard_revision: int
    matrix_revision: int


class CustomProfileRequest(StandardPromotionRequest):
    name: str


class NewProfileRequest(BaseModel):
    name: str
    base_profile_id: str
    standard_revision: int


@router.get("/api/matrix/default-rubric")
def default_rubric():
    return {"rubric": DEFAULT_SCORING_RUBRIC, "version": DEFAULT_RUBRIC_VERSION}


@router.get("/api/matrix/standard")
def standard(request: Request):
    return request.app.state.standards.catalogue()


@router.post("/api/projects/{project_id}/matrix/standard-preview")
def standard_preview(project_id: str, request: Request):
    project = request.app.state.store.get(project_id)
    editable(project)
    if not project.matrix:
        raise ValueError("Es ist keine Bewertungsmatrix vorhanden.")
    return request.app.state.standards.preview(project.matrix)


@router.post("/api/projects/{project_id}/matrix/standard")
def promote_standard(project_id: str, body: StandardPromotionRequest, request: Request):
    with request.app.state.store.lock:
        project = request.app.state.store.get(project_id)
        editable(project)
        if not project.matrix or body.matrix_revision != project.matrix.revision:
            raise ValueError(
                "Der Vergleich wurde inzwischen geändert. Bitte die Vorschau neu öffnen."
            )
        result = request.app.state.standards.promote(project.matrix, body.standard_revision)
    return {"revision": result.revision}


@router.post("/api/projects/{project_id}/matrix/profile")
def create_custom_profile(project_id: str, body: CustomProfileRequest, request: Request):
    with request.app.state.store.lock:
        project = request.app.state.store.get(project_id)
        editable(project)
        if not project.matrix or body.matrix_revision != project.matrix.revision:
            raise ValueError("Der Vergleich wurde inzwischen geändert. Bitte neu laden.")
        return request.app.state.standards.create_profile(
            project.matrix, body.name, body.standard_revision
        )


@router.post("/api/matrix/profiles")
def create_profile_from_standard(body: NewProfileRequest, request: Request):
    return request.app.state.standards.create_profile_from(
        body.base_profile_id, body.name, body.standard_revision
    )


@router.delete("/api/matrix/profiles/{profile_id}")
def remove_custom_profile(profile_id: str, standard_revision: int, request: Request):
    return request.app.state.standards.remove_profile(profile_id, standard_revision)


@router.post("/api/matrix/preview")
async def preview(file: Annotated[UploadFile, File()]):
    name = file.filename or "matrix.xlsm"
    data = await read_upload(file)
    return await asyncio.to_thread(import_matrix, name, data)


@router.get("/api/projects/{project_id}/decision")
def decision(project_id: str, request: Request):
    project = request.app.state.store.get(project_id)
    if not project.matrix:
        raise ValueError("Dieser Vergleich hat noch keine Bewertungsmatrix-Vorlage.")
    return calculate_decision(
        project.matrix,
        project.suppliers,
        project.results,
        project.requirements,
        processing_issues=tuple(project.analysis.processing_issues.values()),
        scores_outdated=project.analysis.scores_outdated,
    )


@router.post("/api/projects/{project_id}/matrix/profile-preview")
def profile_preview(project_id: str, body: ProfileRequest, request: Request):
    project = request.app.state.store.get(project_id)
    if not project.matrix:
        raise ValueError("Es ist keine Matrixvorlage hinterlegt.")
    configuration = (
        standard_configuration(
            project.matrix.template, project.matrix.standard_snapshot, body.profile_id
        )
        if project.matrix.standard_snapshot
        else create_configuration(project.matrix.template, body.profile_id)
    )
    configuration.revision = project.matrix.revision
    configuration.history = project.matrix.history.copy()
    configuration.max_malus = project.matrix.max_malus
    inherited_ids = set()
    if project.matrix.standard_snapshot:
        inherited_ids = {
            r.id
            for r in standard_configuration(
                project.matrix.template, project.matrix.standard_snapshot, project.matrix.profile_id
            ).manual_requirements
        }
    selected_ids = {c.id for c in configuration.criteria}
    present = {r.id for r in configuration.manual_requirements}
    configuration.manual_requirements.extend(
        r.model_copy(
            update={"criterion_ids": [key for key in r.criterion_ids if key in selected_ids]},
            deep=True,
        )
        for r in project.matrix.manual_requirements
        if r.id not in inherited_ids and r.id not in present
    )

    def position_key(criterion):
        return (
            criterion.group_id,
            criterion.position,
            criterion.id
            if criterion.id.startswith("custom-") or criterion.position == "Eigene"
            else "",
        )

    old = {position_key(c): c for c in project.matrix.criteria}
    new = {position_key(c): c for c in configuration.criteria}
    return {
        "configuration": configuration,
        "added": [c.model_dump() for p, c in new.items() if p not in old],
        "removed": [c.model_dump() for p, c in old.items() if p not in new],
        "changed": [
            {"before": old[p].model_dump(), "after": c.model_dump()}
            for p, c in new.items()
            if p in old
            and (
                old[p].id != c.id or old[p].title != c.title or old[p].explanation != c.explanation
            )
        ],
    }


@router.post("/api/projects/{project_id}/matrix/weights/preview")
def weights_preview(project_id: str, body: WeightPreviewRequest, request: Request):
    project = request.app.state.store.get(project_id)
    if not project.matrix:
        raise ValueError("Es ist keine Matrixvorlage hinterlegt.")
    scenario = WeightScenario.model_validate(body.model_dump(exclude={"criteria"}))
    return weights_from_pairwise(
        scenario, body.criteria if body.criteria is not None else project.matrix.criteria
    )


def validate_configuration(matrix, project):
    if matrix.template != project.matrix.template:
        raise ValueError(
            "Die importierte Originalvorlage ist unveränderlich. Bitte Projektkriterien bearbeiten."
        )
    if matrix.standard_snapshot != project.matrix.standard_snapshot:
        raise ValueError("Der gespeicherte Standardstand ist unveränderlich.")
    validate_standard_basis(matrix)
    validate_manual_requirements(matrix)
    if matrix.profile_id not in {p.id for p in matrix.template.profiles}:
        raise ValueError("Unbekanntes Maschinenprofil.")
    if not matrix.criteria or len(matrix.criteria) > 250:
        raise ValueError("Bitte 1 bis 250 Projektkriterien verwenden.")
    if any(
        c.profile_id != matrix.profile_id or c.group_id not in GROUPS or not c.title.strip()
        for c in matrix.criteria
    ):
        raise ValueError(
            "Kriterien müssen einen Titel, das ausgewählte Profil und eine gültige Hauptgruppe enthalten."
        )
    ids = [c.id for c in matrix.criteria]
    scenario_ids = [s.id for s in matrix.scenarios]
    if len(set(ids)) != len(ids) or len(set(scenario_ids)) != len(scenario_ids):
        raise ValueError("Kriterien und Gewichtungsszenarien benötigen eindeutige Kennungen.")
    scenario = next((s for s in matrix.scenarios if s.id == matrix.active_scenario_id), None)
    if not scenario:
        raise ValueError("Das ausgewählte Gewichtungsszenario fehlt.")
    validate_weights(scenario, matrix.criteria)
    supplier_ids = {s.id for s in project.suppliers}
    original_mandatory_ids = {m.id for m in matrix.mandatory}
    if len(original_mandatory_ids) != len(matrix.mandatory):
        raise ValueError("Muss-Kennungen müssen eindeutig sein.")
    mandatory_ids = original_mandatory_ids | {
        c.id for c in matrix.criteria if c.must and not c.requirement_ids
    }
    for items, keys in (
        (matrix.scores, ("supplier_id", "criterion_id")),
        (matrix.mandatory_reviews, ("supplier_id", "mandatory_id")),
    ):
        seen = set()
        for item in items:
            key = tuple(getattr(item, k) for k in keys)
            if key in seen or item.supplier_id not in supplier_ids:
                raise ValueError("Doppelte Bewertung oder unbekannter Lieferant.")
            seen.add(key)
    if any(s.criterion_id not in ids for s in matrix.scores):
        raise ValueError("Eine Punktbewertung verweist auf ein unbekanntes Kriterium.")
    # A must criterion that later gained mapped requirements (or lost "must") is judged
    # through its Einzelurteile. Its former overall review has no target any more and
    # must not block unrelated edits such as weights or score confirmations.
    matrix.mandatory_reviews = [
        m for m in matrix.mandatory_reviews if m.mandatory_id in mandatory_ids
    ]
    for score in matrix.scores:
        if score.confirmed and (score.points is None or not score.rationale.strip()):
            raise ValueError(
                "Bestätigte Punkte benötigen einen Wert und eine nachvollziehbare Begründung."
            )
    # Template rule (06_Evaluation): whole points 0-10, the best solution of every
    # criterion receives 10. Checked for edited rows only, so older stored values
    # never block unrelated edits such as weights.
    before = (
        {(s.supplier_id, s.criterion_id): s.points for s in project.matrix.scores}
        if project.matrix
        else {}
    )
    changed_rows = set()
    for score in matrix.scores:
        key = (score.supplier_id, score.criterion_id)
        unchanged = before[key] == score.points if key in before else score.points is None
        if unchanged:
            continue
        changed_rows.add(score.criterion_id)
        if score.points is not None and score.points != int(score.points):
            raise ValueError("Punkte bitte als ganze Zahl von 0 bis 10 angeben.")
    current = {(s.supplier_id, s.criterion_id) for s in matrix.scores}
    changed_rows.update(
        criterion_id
        for (supplier_id, criterion_id), points in before.items()
        if points is not None and (supplier_id, criterion_id) not in current
    )
    without_best = set(criteria_without_best(matrix, list(supplier_ids)))
    for criterion in matrix.criteria:
        if criterion.id in changed_rows and criterion.id in without_best:
            raise ValueError(
                f"Kriterium {criterion.position} ({criterion.title}): "
                "Mindestens ein Lieferant muss 10 Punkte erhalten."
            )
    for review in matrix.mandatory_reviews:
        if review.confirmed and not review.rationale.strip():
            raise ValueError("Eine bestätigte Muss-Prüfung benötigt eine Begründung.")


@router.put("/api/projects/{project_id}/matrix")
def update_matrix(project_id: str, body: MatrixConfiguration, request: Request):
    store = request.app.state.store
    previous = store.get(project_id)
    editable(previous)
    if not previous.matrix:
        raise ValueError("Es ist keine Matrixvorlage hinterlegt.")
    if body.revision != previous.matrix.revision:
        raise ValueError(
            "Die Konfiguration wurde zwischenzeitlich geändert. Bitte den Vergleich neu laden."
        )
    normalize_rubric_provenance(body.criteria)
    validate_configuration(body, previous)
    updated = previous.model_copy(deep=True)
    changed_rubrics = {
        c.id
        for c in body.criteria
        if any(old.id == c.id and old.rubric != c.rubric for old in previous.matrix.criteria)
    }
    updated.matrix = body.model_copy(deep=True)
    semantic_change = update_matrix_dependencies(updated, previous.matrix)
    updated.matrix.revision += 1
    reason = (
        "Profil, Kriterien oder Anforderungen geändert"
        if semantic_change
        else "Gewichtung oder Entscheidungsdaten geändert"
    )
    updated.matrix.history = previous.matrix.history + [
        {"revision": updated.matrix.revision, "reason": reason}
    ]
    if changed_rubrics:
        for score in updated.matrix.scores:
            if score.criterion_id in changed_rubrics:
                score.confirmed = score.manual = False
    return record_change(store, previous, updated, reason)
