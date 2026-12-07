"""Bundled CGP source and append-only local standard revisions, copied into each project."""

import sqlite3
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from app.adapters.outbound.documents.matrix_import import create_configuration
from app.adapters.outbound.persistence.dedicated_profiles import dedicated_profiles
from app.domain.decision import validate_weights
from app.domain.matrix_models import MatrixTemplate, ProfileAdditions, StandardSnapshot
from app.domain.scoring_defaults import fill_missing_rubrics, normalize_rubric_provenance
from app.infrastructure.paths import resource_root

STANDARD_FILE = resource_root() / "resources" / "standard-matrix.json"


@lru_cache(maxsize=1)
def _bundled_template():
    template = MatrixTemplate.model_validate_json(STANDARD_FILE.read_text(encoding="utf-8"))
    template.profiles.extend(dedicated_profiles(template.profiles))
    return template


def bundled_template():
    return _bundled_template().model_copy(deep=True)


def _without_dedicated(template):
    return template.model_copy(
        update={
            "profiles": [
                profile for profile in template.profiles if profile.base_profile_id is None
            ]
        }
    )


def standard_configuration(template, snapshot, profile_id):
    if snapshot.template_sha256 != template.sha256:
        raise ValueError("Der gespeicherte Standard gehört zu einer anderen Basisvorlage.")
    configuration = create_configuration(template, profile_id)
    extra = snapshot.additions.get(configuration.profile_id, ProfileAdditions())
    configuration.criteria.extend(c.model_copy(deep=True) for c in extra.criteria)
    fill_missing_rubrics(configuration.criteria)
    normalize_rubric_provenance(configuration.criteria)
    configuration.mandatory.extend(m.model_copy(deep=True) for m in extra.mandatory)
    configuration.manual_requirements = [r.model_copy(deep=True) for r in extra.requirements]
    if extra.weights:
        scenario = extra.weights.model_copy(deep=True)
        configuration.scenarios = [scenario]
        configuration.active_scenario_id = scenario.id
    configuration.standard_snapshot = snapshot.model_copy(deep=True)
    validate_weights(configuration.scenarios[0], configuration.criteria)
    return configuration


def validate_standard_basis(configuration):
    """Project weights, applicability and rubrics remain editable; source texts stay intact."""
    if not configuration.standard_snapshot:
        return
    basis = standard_configuration(
        configuration.template, configuration.standard_snapshot, configuration.profile_id
    )
    fields = (
        "id",
        "profile_id",
        "position",
        "group_id",
        "title",
        "explanation",
        "example",
        "source",
    )
    actual = {c.id: c for c in configuration.criteria}
    for criterion in basis.criteria:
        if criterion.id not in actual or any(
            getattr(actual[criterion.id], key) != getattr(criterion, key) for key in fields
        ):
            raise ValueError("Standardkriterien bleiben erhalten. Bitte eigene Kriterien ergänzen.")
    for items, originals, excluded in (
        (configuration.mandatory, basis.mandatory, {"active"}),
        (configuration.manual_requirements, basis.manual_requirements, set()),
    ):
        actual_items = {item.id: item for item in items}
        if any(
            old.id not in actual_items
            or actual_items[old.id].model_dump(exclude=excluded) != old.model_dump(exclude=excluded)
            for old in originals
        ):
            raise ValueError("Anforderungen aus dem Standard bleiben erhalten. Bitte ergänzen.")


class MatrixStandardStore:
    def __init__(self, directory: Path):
        self.database = directory / "matrix-standards.sqlite3"
        with self._connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS versions (revision INTEGER PRIMARY KEY, "
                "payload TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
            initial = StandardSnapshot(template_sha256=bundled_template().sha256)
            db.execute(
                "INSERT OR IGNORE INTO versions (revision, payload) VALUES (1, ?)",
                (initial.model_dump_json(),),
            )

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.database, timeout=20)
        try:
            connection.execute("PRAGMA synchronous=FULL")
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _latest(db):
        payload = db.execute(
            "SELECT payload FROM versions ORDER BY revision DESC LIMIT 1"
        ).fetchone()
        snapshot = StandardSnapshot.model_validate_json(payload[0])
        if snapshot.template_sha256 != bundled_template().sha256:
            raise ValueError("Die Basisvorlage wurde geändert; der Standard muss migriert werden.")
        return snapshot

    def snapshot(self):
        with self._connect() as db:
            return self._latest(db)

    def catalogue(self):
        template, snapshot = bundled_template(), self.snapshot()
        profiles = []
        for profile in template.profiles:
            config = standard_configuration(template, snapshot, profile.id)
            profiles.append(
                {
                    "id": profile.id,
                    "name": profile.name,
                    "criteria": config.criteria,
                    "mandatory": config.mandatory,
                    "requirements": config.manual_requirements,
                    "weights": config.scenarios[0],
                }
            )
        return {"revision": snapshot.revision, "profiles": profiles, "source": template.filename}

    def configuration(self, profile_id, expected_revision):
        snapshot = self.snapshot()
        if expected_revision != snapshot.revision:
            raise ValueError(
                "Der Standard wurde inzwischen ergänzt. Bitte die Profilauswahl neu laden."
            )
        if not profile_id:
            raise ValueError("Bitte einen Maschinentyp auswählen.")
        return standard_configuration(bundled_template(), snapshot, profile_id)

    def _promotion(self, matrix, snapshot):
        if not matrix.standard_snapshot or _without_dedicated(
            matrix.template
        ) != _without_dedicated(bundled_template()):
            raise ValueError(
                "Nur Vergleiche mit der hinterlegten Standardvorlage können sie ergänzen."
            )
        current = standard_configuration(matrix.template, snapshot, matrix.profile_id)
        added = {}
        for key, proposed, existing, excluded in (
            (
                "criteria",
                matrix.criteria,
                current.criteria,
                {"requirement_ids", "active", "must", "rubric", "rubric_default_version"},
            ),
            ("mandatory", matrix.mandatory, current.mandatory, {"active"}),
            ("requirements", matrix.manual_requirements, current.manual_requirements, set()),
        ):
            by_id = {item.id: item for item in existing}
            new = []
            for item in proposed:
                if item.id in by_id:
                    if item.model_dump(exclude=excluded) != by_id[item.id].model_dump(
                        exclude=excluded
                    ):
                        raise ValueError(
                            "Der Standard kann nur ergänzt werden; bestehende Einträge bleiben erhalten."
                        )
                elif getattr(item, "active", True):
                    new.append(item.model_copy(deep=True))
            added[key] = new
        if not any(added.values()):
            raise ValueError(
                "Keine neuen aktiven Kriterien oder Anforderungen für den Standard vorhanden."
            )
        extra = snapshot.additions.get(matrix.profile_id, ProfileAdditions()).model_copy(deep=True)
        for criterion in added["criteria"]:
            criterion.requirement_ids = []
        extra.criteria.extend(added["criteria"])
        extra.mandatory.extend(added["mandatory"])
        extra.requirements.extend(added["requirements"])
        next_snapshot = snapshot.model_copy(deep=True)
        if added["criteria"]:
            scenario = next(
                s for s in matrix.scenarios if s.id == matrix.active_scenario_id
            ).model_copy(deep=True)
            scenario.name = "Standardgewichtung mit Ergänzungen"
            validate_weights(scenario, current.criteria + added["criteria"])
            extra.weights = scenario
        next_snapshot.additions[matrix.profile_id] = extra
        next_snapshot.revision += 1
        candidate = standard_configuration(matrix.template, next_snapshot, matrix.profile_id)
        ids = {c.id for c in candidate.criteria}
        if (
            len(candidate.criteria) > 250
            or len(candidate.manual_requirements) > 250
            or any(set(r.criterion_ids) - ids for r in candidate.manual_requirements)
        ):
            raise ValueError(
                "Die Ergänzungen überschreiten das Limit oder verweisen auf fehlende Kriterien."
            )
        return added, next_snapshot

    def preview(self, matrix):
        snapshot = self.snapshot()
        added, _ = self._promotion(matrix, snapshot)
        return {"revision": snapshot.revision, **added}

    def promote(self, matrix, expected_revision):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._latest(db)
            if snapshot.revision != expected_revision:
                raise ValueError(
                    "Der Standard wurde inzwischen ergänzt. Bitte die Vorschau erneut öffnen."
                )
            _, updated = self._promotion(matrix, snapshot)
            db.execute(
                "INSERT INTO versions (revision, payload) VALUES (?, ?)",
                (updated.revision, updated.model_dump_json()),
            )
        return updated
