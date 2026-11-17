"""Transactional local checkpoints and immutable revisions; legacy JSON is retained."""

import json
import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from .evidence_models import CoverageRecord, EvidenceJob
from .models import Project, now
from .paths import data_directory, resource_root

ROOT = resource_root()
DATA_DIR = data_directory()
logger = logging.getLogger(__name__)


class ProjectStore:
    def __init__(self, directory: Path = DATA_DIR):
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.database = self.directory / "projects.sqlite3"
        self.lock = RLock()
        self.projects: dict[str, Project] = {}
        # Completed job payloads and coverage records are append-only in the pipeline.
        # Keep object references and scalar state, so unchanged prompts are never
        # serialized again at every checkpoint. Replaced objects are written afresh.
        self._journal_cache: dict[str, dict[str, dict]] = {}
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS revisions (project_id TEXT NOT NULL, revision INTEGER NOT NULL, "
                "reason TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL, "
                "PRIMARY KEY(project_id, revision))"
            )
            for table in ("evidence_jobs", "evidence_coverage"):
                db.execute(
                    f"CREATE TABLE IF NOT EXISTS {table} (project_id TEXT NOT NULL, id TEXT NOT NULL, "
                    "payload TEXT NOT NULL, PRIMARY KEY(project_id,id))"
                )
            for identifier, payload in db.execute("SELECT id, payload FROM projects"):
                self.projects[identifier] = Project.model_validate_json(payload)
            for table, field, model in (
                ("evidence_jobs", "jobs", EvidenceJob),
                ("evidence_coverage", "coverage", CoverageRecord),
            ):
                for identifier, key, payload in db.execute(
                    f"SELECT project_id,id,payload FROM {table}"
                ):
                    if identifier in self.projects:
                        getattr(self.projects[identifier].analysis, field)[key] = (
                            model.model_validate_json(payload)
                        )
        # Also migrate embedded journals in older SQLite snapshots atomically.
        for project in self.projects.values():
            self.save(project)
        for path in sorted(self.directory.glob("*.json")):
            # Legacy checkpoints were named "<project id>.json". Exports, revision
            # downloads or diagnostics saved here must never replace SQLite state
            # and must never prevent the application from starting.
            if path.stem in self.projects:
                continue
            try:
                project = Project.model_validate_json(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                logger.warning(
                    "Legacy-Datei %s wurde nicht importiert: %s", path.name, type(error).__name__
                )
                continue
            if project.id != path.stem or project.id in self.projects:
                logger.warning(
                    "Legacy-Datei %s wurde nicht importiert: Dateiname und Projektkennung "
                    "stimmen nicht überein oder das Projekt existiert bereits.",
                    path.name,
                )
                continue
            self.save(project)
        for project in self.projects.values():
            if project.run.status == "running":
                project.run.status = "paused"
                for session in project.analysis.comparison_sessions.values():
                    if session.status == "active":
                        session.status = "interrupted"
                        session.close_reason = "server_restart"
                for key, job in project.analysis.jobs.items():
                    if job.status == "running":
                        project.analysis.jobs[key] = job.model_copy(
                            update={
                                "status": "cancelled",
                                "error": "Arbeitspaket durch Serverunterbrechung abgebrochen.",
                            }
                        )
                project.run.pause_requested = False
                project.run.current_requirement = None
                project.run.current_supplier = None
                project.run.current_document = None
                project.run.current_page = None
                project.run.error = (
                    "Der Server wurde unterbrochen. Bereits gespeicherte Bewertungen sind erhalten."
                )
                self.save(project)

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.database, timeout=20)
        try:
            connection.execute("PRAGMA synchronous=NORMAL")
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _state(field, item):
        if field == "coverage":
            return (item.complete,)
        return (item.status, item.attempts, item.output_tokens_bound, item.error, id(item.result))

    def _write(self, db, project):
        project.run.updated_at = now()
        cached = self._journal_cache.get(project.id, {})
        next_cache = {}
        for table, field in (("evidence_jobs", "jobs"), ("evidence_coverage", "coverage")):
            previous = cached.get(field, {})
            entries = getattr(project.analysis, field)
            current = {}
            for key, item in entries.items():
                state = self._state(field, item)
                prior = previous.get(key)
                if prior is None or prior[0] is not item or prior[1] != state:
                    db.execute(
                        f"INSERT INTO {table}(project_id,id,payload) VALUES (?,?,?) "
                        "ON CONFLICT(project_id,id) DO UPDATE SET payload=excluded.payload",
                        (project.id, key, item.model_dump_json()),
                    )
                current[key] = (item, state)
            # Fingerprint changes clear coverage; never resurrect removed records.
            if previous:
                removed = previous.keys() - entries.keys()
            else:
                removed = {
                    row[0]
                    for row in db.execute(
                        f"SELECT id FROM {table} WHERE project_id=?", (project.id,)
                    )
                } - entries.keys()
            db.executemany(
                f"DELETE FROM {table} WHERE project_id=? AND id=?",
                [(project.id, key) for key in removed],
            )
            next_cache[field] = current
        db.execute(
            "INSERT INTO projects(id,payload) VALUES (?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
            (project.id, project.model_dump_json(exclude={"analysis": {"jobs", "coverage"}})),
        )
        return next_cache

    def save(self, project: Project, *, archive: Project | None = None, reason: str = ""):
        """Persist a checkpoint; an optional prior revision is archived atomically."""
        with self.lock:
            with self._connect() as db:
                if archive is not None:
                    db.execute(
                        "INSERT OR IGNORE INTO revisions VALUES (?,?,?,?,?)",
                        (archive.id, archive.revision, reason, now(), archive.model_dump_json()),
                    )
                cache = self._write(db, project)
            self._journal_cache[project.id] = cache
            self.projects[project.id] = project

    def commit(self, previous: Project, updated: Project, reason: str):
        """Archive and publish a compared revision in one durable transaction."""
        with self.lock:
            current = self.get(previous.id)
            if current.revision != previous.revision:
                raise ValueError(
                    "Das Projekt wurde inzwischen geändert. Bitte den aktuellen Stand laden."
                )
            with self._connect() as db:
                db.execute(
                    "INSERT OR IGNORE INTO revisions VALUES (?,?,?,?,?)",
                    (previous.id, previous.revision, reason, now(), previous.model_dump_json()),
                )
                cache = self._write(db, updated)
            self._journal_cache[updated.id] = cache
            self.projects[updated.id] = updated

    def archive(self, project: Project, reason: str):
        with self.lock, self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO revisions VALUES (?,?,?,?,?)",
                (project.id, project.revision, reason, now(), project.model_dump_json()),
            )

    def revisions(self, project_id: str):
        self.get(project_id)
        with self._connect() as db:
            return [
                {"revision": row[0], "reason": row[1], "created_at": row[2]}
                for row in db.execute(
                    "SELECT revision,reason,created_at FROM revisions WHERE project_id=? ORDER BY revision DESC",
                    (project_id,),
                )
            ]

    def revision(self, project_id: str, revision: int):
        self.get(project_id)
        with self._connect() as db:
            row = db.execute(
                "SELECT payload FROM revisions WHERE project_id=? AND revision=?",
                (project_id, revision),
            ).fetchone()
        if not row:
            raise KeyError("Projektversion nicht gefunden.")
        return json.loads(row[0])

    def get(self, project_id: str) -> Project:
        if project_id not in self.projects:
            raise KeyError("Vergleich nicht gefunden.")
        return self.projects[project_id]

    def latest(self):
        return max(tuple(self.projects.values()), key=lambda p: p.created_at, default=None)
