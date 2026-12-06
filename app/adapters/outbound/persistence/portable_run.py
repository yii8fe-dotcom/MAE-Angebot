"""Load a verified recorded project into an unused normal application data directory."""

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from app.infrastructure.paths import data_directory, resource_root

ROOT = resource_root()
# No recorded comparison ships with the application; a bundle is only loaded when
# one is passed explicitly.
DEFAULT_BUNDLE = None


def filesystem_path(path):
    """Keep archived source paths usable in deeply nested Windows checkouts."""
    absolute = str(path.resolve())
    if os.name != "nt" or absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def digest(path):
    with filesystem_path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def safe_path(root, name):
    relative = PurePosixPath(name)
    if (
        not name
        or "\\" in name
        or ":" in name
        or relative.is_absolute()
        or any(part in ("", ".", "..") for part in name.split("/"))
    ):
        raise ValueError(f"Unzulässiger Archivpfad: {name}")
    target = (root / Path(relative)).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError(f"Archivpfad verlässt den Zielordner: {name}")
    return filesystem_path(target)


def verify_bundle(bundle, *, verify_repository_inputs=True, verify_companion_files=True):
    manifest = json.loads((bundle / "MANIFEST.json").read_text(encoding="utf-8"))
    if manifest["schema_version"] != 1:
        raise ValueError("Unbekannte Archivversion.")
    for name, expected in manifest["files"].items():
        if not verify_companion_files and name != manifest["archive"]:
            continue
        path = safe_path(bundle, name)
        if path.stat().st_size != expected["bytes"] or digest(path) != expected["sha256"]:
            raise ValueError(f"Prüfsumme stimmt nicht: {name}")
    for name, expected in manifest["repository_inputs"].items() if verify_repository_inputs else ():
        path = safe_path(ROOT, name)
        if digest(path) != expected["sha256"]:
            raise ValueError(f"Eingabedokument wurde verändert: {name}")
    archive_path = safe_path(bundle, manifest["archive"])
    if manifest["archive"] not in manifest["files"]:
        raise ValueError("Die Archivdatei besitzt keine Prüfsumme.")
    with zipfile.ZipFile(archive_path) as archive:
        members = archive.infolist()
        names = [item.filename for item in members]
        if len(names) != len({name.casefold() for name in names}) or set(names) != set(
            manifest["archive_members"]
        ):
            raise ValueError("Die Archivdateiliste stimmt nicht mit dem Manifest überein.")
        for item in members:
            safe_path(bundle, item.filename)
            if item.is_dir() or stat.S_ISLNK(item.external_attr >> 16):
                raise ValueError("Verzeichnis- und Linkeinträge sind im Archiv nicht zulässig.")
            expected = manifest["archive_members"][item.filename]
            with archive.open(item) as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if item.file_size != expected["bytes"] or actual != expected["sha256"]:
                raise ValueError(f"Archivinhalt wurde verändert: {item.filename}")
        raw = archive.read("run-01/final/project.json")
    project = json.loads(raw)
    if project["id"] != manifest["project_id"] or project["run"]["id"] != manifest["run_id"]:
        raise ValueError("Die Laufkennung stimmt nicht mit dem Manifest überein.")
    if project["is_demo"] or project["run"]["mode"] != "copilot":
        raise ValueError("Das Archiv enthält keinen gespeicherten Copilot-Lauf.")
    if project["run"]["status"] not in ("completed", "completed_with_warnings"):
        raise ValueError("Der archivierte Lauf ist nicht beendet.")
    return manifest, project


def extract_data(bundle, manifest, raw, destination):
    """Extract only application data and verify the database against its export."""
    from app.domain.evidence_models import CoverageRecord, EvidenceJob
    from app.domain.models import Project

    expected = Project.model_validate(raw)
    prefix = "run-01/profile/data/"
    with zipfile.ZipFile(bundle / manifest["archive"]) as archive:
        for item in archive.infolist():
            if not item.filename.startswith(prefix):
                continue
            name = item.filename.removeprefix(prefix)
            if name not in {
                "projects.sqlite3",
                "analysis-chats.sqlite3",
                "matrix-standards.sqlite3",
            } and not name.startswith(("assets/", "diagnostics/")):
                raise ValueError(f"Unzulässige Profildatei: {name}")
            target = safe_path(destination, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)

    database = safe_path(destination, "projects.sqlite3")
    # Validation is read-only: opening an ordinary ProjectStore updates its
    # local save timestamp, whereas this step must preserve the archived bytes.
    database_uri = "file:" + quote(str(database), safe="/\\:") + "?mode=ro"
    with closing(sqlite3.connect(database_uri, uri=True)) as connection:
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Die Projektdatenbank ist beschädigt.")
        rows = connection.execute("SELECT id,payload FROM projects").fetchall()
        if len(rows) != 1 or rows[0][0] != expected.id:
            raise ValueError("Die Datenbank enthält nicht ausschließlich den angegebenen Lauf.")
        stored = Project.model_validate_json(rows[0][1])
        for table, field, model in (
            ("evidence_jobs", "jobs", EvidenceJob),
            ("evidence_coverage", "coverage", CoverageRecord),
        ):
            for project_id, key, payload in connection.execute(
                f"SELECT project_id,id,payload FROM {table}"
            ):
                if project_id != expected.id:
                    raise ValueError("Das Auftragsjournal gehört zu einem anderen Projekt.")
                getattr(stored.analysis, field)[key] = model.model_validate_json(payload)
        if stored.model_dump(mode="json") != expected.model_dump(mode="json"):
            raise ValueError("Datenbank und Projekt-Export stimmen nicht überein.")
    for document in stored.documents:
        if not document.original_path:
            raise ValueError(f"Originaldokument fehlt: {document.name}")
        path = safe_path(destination, document.original_path)
        if digest(path) != document.sha256:
            raise ValueError(f"Originaldokument fehlt oder wurde verändert: {document.name}")
    return stored


def hydrate_empty_data(directory, bundle=None):
    """Install once, without touching existing projects, credentials or settings."""
    directory = Path(directory).resolve()
    if directory.exists() and (not directory.is_dir() or any(directory.iterdir())):
        return False
    bundle = bundle if bundle is not None else DEFAULT_BUNDLE
    if bundle is None:
        return False
    bundle = Path(bundle)
    if not (bundle / "MANIFEST.json").is_file():
        return False
    manifest, raw = verify_bundle(
        bundle, verify_repository_inputs=False, verify_companion_files=False
    )
    directory.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".mae-hydrate-", dir=directory.parent))
    try:
        extract_data(bundle, manifest, raw, stage)
        # Never replace a data directory populated while verification was running.
        if directory.exists():
            if not directory.is_dir() or any(directory.iterdir()):
                return False
            directory.rmdir()
        try:
            stage.rename(directory)
        except FileExistsError:
            return False
    finally:
        if stage.exists():
            if stage.resolve().parent != directory.parent or not stage.name.startswith(
                ".mae-hydrate-"
            ):
                raise ValueError("Unerwarteter temporärer Datenpfad.")
            shutil.rmtree(filesystem_path(stage))
    return True


def open_store(directory=None, *, bundle=None):
    """Normal startup factory, shared by source and packaged desktop launches."""
    from app.adapters.outbound.persistence.store import ProjectStore

    directory = Path(directory) if directory is not None else data_directory()
    hydrate_empty_data(directory, bundle)
    return ProjectStore(directory)
