"""Bundled CGP source and append-only local standard revisions, copied into each project."""

import sqlite3
import unicodedata
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from app.adapters.outbound.documents.matrix_import import create_configuration
from app.adapters.outbound.persistence.dedicated_profiles import dedicated_profiles
from app.domain.decision import validate_weights
from app.domain.matrix_models import (
    GROUPS,
    MaterialProfile,
    MatrixTemplate,
    ProfileAdditions,
    StandardSnapshot,
)
from app.domain.matrix_validation import validate_manual_requirements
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


def standard_template(snapshot):
    """The bundled profiles plus the custom profiles stored in this standard version."""
    template = bundled_template()
    template.profiles.extend(p.model_copy(deep=True) for p in snapshot.profiles)
    return template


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


def _require_standard_basis(matrix, message):
    if not matrix.standard_snapshot or _without_dedicated(matrix.template) != _without_dedicated(
        bundled_template()
    ):
        raise ValueError(message)


def _profile_name(name):
    return " ".join(unicodedata.normalize("NFC", name).split())


def _custom_profile(matrix, snapshot, name):
    """Copy the comparison's active criteria, weights and checks into a new profile."""
    _require_standard_basis(
        matrix,
        "Nur Vergleiche aus der hinterlegten Standardvorlage können als Profil gespeichert werden.",
    )
    name = _profile_name(name)
    if not name or len(name) > 120:
        raise ValueError("Bitte einen Profilnamen mit 1 bis 120 Zeichen eingeben.")
    template = standard_template(snapshot)
    if any(_profile_name(p.name).casefold() == name.casefold() for p in template.profiles):
        raise ValueError(f"Ein Profil mit dem Namen „{name}“ gibt es bereits.")
    source = next((p for p in matrix.template.profiles if p.id == matrix.profile_id), None)
    roots = {p.id: p for p in bundled_template().profiles if p.base_profile_id is None}
    root = roots.get((source.base_profile_id or source.id) if source else "")
    if root is None:
        raise ValueError("Das Basisprofil dieses Vergleichs ist nicht bekannt.")
    profile_id = f"eigen-{uuid4().hex[:12]}"
    renamed, criteria = {}, []
    for number, criterion in enumerate((c for c in matrix.criteria if c.active), 1):
        renamed[criterion.id] = f"{profile_id}:{number}"
        criteria.append(
            criterion.model_copy(
                deep=True,
                update={
                    "id": renamed[criterion.id],
                    "profile_id": profile_id,
                    "requirement_ids": [],
                },
            )
        )
    scenario = next(s for s in matrix.scenarios if s.id == matrix.active_scenario_id).model_copy(
        deep=True
    )
    scenario.id = f"{profile_id}-weights"
    scenario.name = "Standardgewichtung"
    scenario.sub = {renamed[key]: value for key, value in scenario.sub.items() if key in renamed}
    pairwise = {}
    for group in GROUPS:
        choices = scenario.pairwise_sub.get(group, {})
        ids = [c.id for c in matrix.criteria if c.active and c.group_id == group]
        moved = {
            f"{renamed[left]}|{renamed[right]}": choices[f"{left}|{right}"]
            for left in ids
            for right in ids
            if f"{left}|{right}" in choices
        }
        if moved:
            pairwise[group] = moved
    scenario.pairwise_sub = pairwise
    profile = MaterialProfile(
        id=profile_id,
        name=name,
        index=root.index,
        criteria=criteria,
        base_profile_id=root.id,
        weights=scenario,
        mandatory=[m.model_copy(deep=True) for m in matrix.mandatory if m.active],
    )
    requirements = [
        r.model_copy(
            deep=True,
            update={"criterion_ids": [renamed[key] for key in r.criterion_ids if key in renamed]},
        )
        for r in matrix.manual_requirements
    ]
    updated = snapshot.model_copy(deep=True)
    updated.profiles.append(profile)
    if requirements:
        updated.additions[profile_id] = ProfileAdditions(requirements=requirements)
    updated.revision += 1
    candidate = standard_configuration(standard_template(updated), updated, profile_id)
    if len(candidate.criteria) > 250:
        raise ValueError("Ein Profil kann höchstens 250 Kriterien enthalten.")
    validate_manual_requirements(candidate)
    return profile, updated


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
        snapshot = self.snapshot()
        template = standard_template(snapshot)
        custom = {p.id for p in snapshot.profiles}
        profiles = []
        for profile in template.profiles:
            config = standard_configuration(template, snapshot, profile.id)
            profiles.append(
                {
                    "id": profile.id,
                    "name": profile.name,
                    "custom": profile.id in custom,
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
        return standard_configuration(standard_template(snapshot), snapshot, profile_id)

    def _promotion(self, matrix, snapshot):
        _require_standard_basis(
            matrix, "Nur Vergleiche mit der hinterlegten Standardvorlage können sie ergänzen."
        )
        available = {p.id for p in standard_template(snapshot).profiles}
        if matrix.profile_id not in available:
            raise ValueError(
                "Das eigene Profil dieses Vergleichs wurde entfernt. "
                "Der Standard kann dafür nicht mehr ergänzt werden."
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

    def _append(self, change, expected_revision):
        """Store the next standard version if nobody changed the standard meanwhile."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            snapshot = self._latest(db)
            if snapshot.revision != expected_revision:
                raise ValueError(
                    "Der Standard wurde inzwischen geändert. Bitte neu laden und erneut versuchen."
                )
            result, updated = change(snapshot)
            db.execute(
                "INSERT INTO versions (revision, payload) VALUES (?, ?)",
                (updated.revision, updated.model_dump_json()),
            )
        return result, updated

    def create_profile(self, matrix, name, expected_revision):
        profile, updated = self._append(
            lambda snapshot: _custom_profile(matrix, snapshot, name), expected_revision
        )
        return {"revision": updated.revision, "profile_id": profile.id, "name": profile.name}

    def create_profile_from(self, base_profile_id, name, expected_revision):
        """Copy an existing profile's current standard configuration into a new profile."""

        def change(snapshot):
            template = standard_template(snapshot)
            if base_profile_id not in {p.id for p in template.profiles}:
                raise ValueError("Das gewählte Basisprofil ist nicht bekannt.")
            source = standard_configuration(template, snapshot, base_profile_id)
            return _custom_profile(source, snapshot, name)

        profile, updated = self._append(change, expected_revision)
        return {"revision": updated.revision, "profile_id": profile.id, "name": profile.name}

    def remove_profile(self, profile_id, expected_revision):
        def change(snapshot):
            if any(p.id == profile_id for p in bundled_template().profiles):
                raise ValueError("Mitgelieferte Profile können nicht entfernt werden.")
            if profile_id not in {p.id for p in snapshot.profiles}:
                raise ValueError("Nur vorhandene eigene Profile können entfernt werden.")
            updated = snapshot.model_copy(deep=True)
            updated.profiles = [p for p in updated.profiles if p.id != profile_id]
            updated.revision += 1
            return None, updated

        _, updated = self._append(change, expected_revision)
        return {"revision": updated.revision}
