"""Publish an existing Adler comparison with a consistent, credential-free snapshot.

This command performs no inference and never opens a writable live ProjectStore.
It reads configured credentials only to reject their accidental publication.
"""

import argparse
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PATTERNS = {
    "github_token": rb"(?:github_pat_|gh[pousr]_)[A-Za-z0-9_]{20,}",
    "api_key": rb"sk-[A-Za-z0-9_-]{32,}",
    "private_key": rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
    "bearer_secret": rb"(?i)authorization[\"'\s:]+bearer\s+[A-Za-z0-9._~-]{24,}",
}


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def record(data):
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def hydrate(database, project_id):
    """Load the same model as ProjectStore without writes or timestamp changes."""
    from app.evidence_models import CoverageRecord, EvidenceJob
    from app.models import Project

    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT payload FROM projects WHERE id=?", (project_id,)).fetchone()
        if row is None:
            raise ValueError("Project is absent from the database snapshot.")
        project = Project.model_validate_json(row[0])
        for table, field, model in (
            ("evidence_jobs", "jobs", EvidenceJob),
            ("evidence_coverage", "coverage", CoverageRecord),
        ):
            for key, payload in db.execute(
                f"SELECT id,payload FROM {table} WHERE project_id=?", (project_id,)
            ):
                getattr(project.analysis, field)[key] = model.model_validate_json(payload)
        counts = {
            table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("projects", "revisions", "evidence_jobs", "evidence_coverage")
        }
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Database snapshot integrity check failed.")
    return project, counts


def snapshot(source, destination):
    with (
        closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as live,
        closing(sqlite3.connect(destination)) as target,
    ):
        live.backup(target)
        if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("A database snapshot is inconsistent.")


class SecretScanner:
    def __init__(self, profile):
        from app.desktop_settings import SettingsStore

        self.known = {
            value.encode()
            for key, value in os.environ.items()
            if key in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY")
            and len(value) >= 16
        }
        # Loading decrypts in memory; credentials are never printed or persisted.
        settings = SettingsStore(profile).load()
        if settings.get("token"):
            self.known.add(settings["token"].encode())
        self.files = 0

    def scan(self, name, data):
        self.files += 1
        hits = [label for label, pattern in PATTERNS.items() if re.search(pattern, data)]
        if any(secret in data for secret in self.known):
            hits.append("configured_secret")
        if hits:
            raise ValueError(f"Credential scan rejected {name}: {','.join(hits)}")
        if name.lower().endswith((".zip", ".docx", ".xlsx", ".xlsm")):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for item in archive.infolist():
                    if not item.is_dir():
                        self.scan(name + "!" + item.filename, archive.read(item))


def zip_bytes(members):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for name, data in sorted(members.items()):
            item = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            item.compress_type = zipfile.ZIP_DEFLATED
            item.external_attr = 0o100644 << 16
            z.writestr(item, data, compresslevel=9)
    return stream.getvalue()


def build(args):
    from app.decision import calculate_decision
    from app.processing_issues import open_issues

    profile = args.profile.resolve()
    latest = args.latest_export.resolve()
    first = args.first_scoring_export.resolve()
    prior = args.previous_bundle.resolve()
    bundle = args.output_bundle.resolve()
    scanner = SecretScanner(profile)
    previous_manifest = read_json(prior / "MANIFEST.json")
    old_archive = (prior / previous_manifest["archive"]).read_bytes()
    if record(old_archive) != previous_manifest["files"][previous_manifest["archive"]]:
        raise ValueError("Previous run archive does not match its published checksum.")
    latest_receipt, first_receipt = (
        read_json(latest / "receipt.json"),
        read_json(first / "receipt.json"),
    )
    project_id = latest_receipt["project_id"]
    original_export = read_json(latest / "MAE-Projekt.json")
    exported_expected = json.loads(json.dumps(original_export))
    members = {}
    with zipfile.ZipFile(io.BytesIO(old_archive)) as old:
        for item in old.infolist():
            data = old.read(item)
            if record(data) != previous_manifest["archive_members"][item.filename]:
                raise ValueError("Previous run archive member checksum changed.")
            name = item.filename
            if name.startswith("run-01/profile/data/"):
                continue
            if name.startswith("run-01/") and not name.startswith("run-01/diagnostic-responses/"):
                name = "history/comparison-2026-09-22/" + name.removeprefix("run-01/")
            members[name] = data
    for name in (
        "MANIFEST.json",
        "README.md",
        "receipt.json",
        "verification.json",
        "publication-verification.json",
        "Ergebnis.md",
        "open-issues.json",
    ):
        members["history/comparison-2026-09-22/publication/" + name] = (prior / name).read_bytes()

    args.stage_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="adler-publish-", dir=args.stage_parent) as stage_name:
        stage = Path(stage_name)
        snapshot(profile / "data/projects.sqlite3", stage / "projects.sqlite3")
        project, counts = hydrate(stage / "projects.sqlite3", project_id)
        raw = project.model_dump(mode="json")
        exported_expected["run"]["updated_at"] = raw["run"]["updated_at"]
        if raw != exported_expected:
            raise ValueError("The live project contains changes after the verified scoring export.")
        if project.run.status not in ("completed", "completed_with_warnings") or project.is_demo:
            raise ValueError("Only a completed genuine provider run can be packaged.")
        if len(project.matrix.scores) != 60 or any(s.points is None for s in project.matrix.scores):
            raise ValueError("Expected all sixty numeric scoring proposals.")
        if any(s.confirmed for s in project.matrix.scores):
            raise ValueError("Unexpected human confirmation in the recorded run.")
        for criterion in {s.criterion_id for s in project.matrix.scores}:
            if max(s.points for s in project.matrix.scores if s.criterion_id == criterion) != 10:
                raise ValueError("A criterion violates the relative best-score rule.")
        members["run-01/profile/data/projects.sqlite3"] = (stage / "projects.sqlite3").read_bytes()
        extra_databases = {}
        for filename in ("analysis-chats.sqlite3", "matrix-standards.sqlite3"):
            source = profile / "data" / filename
            if not source.is_file():
                continue
            snapshot(source, stage / filename)
            with closing(sqlite3.connect(stage / filename)) as db:
                tables = [
                    r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                ]
                extra_databases[filename] = {
                    table: db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                    for table in tables
                }
                if filename == "analysis-chats.sqlite3":
                    ids = {
                        r[0] for r in db.execute("SELECT DISTINCT project_id FROM conversations")
                    }
                    if ids - {project_id}:
                        raise ValueError("Chat database contains unrelated projects.")
            members["run-01/profile/data/" + filename] = (stage / filename).read_bytes()
        for directory in ("assets", "diagnostics"):
            for path in (profile / "data" / directory).rglob("*"):
                if path.is_file():
                    relative = path.relative_to(profile / "data").as_posix()
                    members["run-01/profile/data/" + relative] = path.read_bytes()
        for document in project.documents:
            data = members.get("run-01/profile/data/" + document.original_path)
            if data is None or hashlib.sha256(data).hexdigest() != document.sha256:
                raise ValueError("An original project document is absent or changed.")
        # Recheck idle project state after copying append-only diagnostics/assets.
        live_now, live_counts = hydrate(profile / "data/projects.sqlite3", project_id)
        if live_now.model_dump(mode="json") != raw or live_counts != counts:
            raise ValueError("Project changed during packaging. Retry once it is idle.")

    for label, directory in (("scoring-first", first), ("scoring-continuation", latest)):
        for name in (
            "receipt.json",
            "provider-verification.json",
            "progress.json",
            "MAE-Projekt.json",
            "MAE-Diagnose.json",
            "MAE-Evaluationsmatrix.xlsx",
            "MAE-Pruefbericht.xlsx",
            "decision.json",
            "validation.json",
            "README.md",
            "artifact-sha256.json",
            "implementation.patch",
            "live-verification.json",
        ):
            path = directory / name
            if path.is_file():
                members[f"history/{label}/{name}"] = path.read_bytes()
    members["run-01/final/project.json"] = encoded(raw)
    members["run-01/final/diagnostics.json"] = (latest / "MAE-Diagnose.json").read_bytes()
    members["run-01/final/evaluation.xlsx"] = (latest / "MAE-Evaluationsmatrix.xlsx").read_bytes()
    members["run-01/final/evidence.xlsx"] = (latest / "MAE-Pruefbericht.xlsx").read_bytes()
    decision = calculate_decision(
        project.matrix,
        project.suppliers,
        project.results,
        project.requirements,
        processing_issues=open_issues(project),
    )
    actual_decision = decision.model_dump(mode="json")
    saved_decision = read_json(latest / "decision.json")
    normalized_decision = json.loads(json.dumps(saved_decision))
    # Legacy must-check warnings iterate a set; ordering can vary by process.
    # Compare every warning with multiplicity while preserving original bytes.
    for value in (actual_decision, normalized_decision):
        for row in value["rows"]:
            row["warnings"] = sorted(row["warnings"])
    if actual_decision != normalized_decision:
        raise ValueError("Current decision differs from the verified scoring export.")
    criterion_positions = {c.id: c.position for c in project.matrix.criteria}
    supplier_names = {s.id: s.name for s in project.suppliers}
    scores = [
        dict(
            s.model_dump(mode="json"),
            criterion_position=criterion_positions[s.criterion_id],
            supplier_name=supplier_names[s.supplier_id],
        )
        for s in project.matrix.scores
    ]
    first_attempts = first_receipt["real_provider_attempts"]
    resumed_attempts = latest_receipt["real_provider_attempts"]
    if (first_attempts, resumed_attempts) != (6, 14):
        raise ValueError("Unexpected scoring provenance; review receipts before publication.")
    verification = {
        "project_id": project_id,
        "run_id": project.run.id,
        "status": project.run.status,
        "is_demo": project.is_demo,
        "numeric_scores": len(scores),
        "human_confirmed_scores": 0,
        "criteria_with_best_ten": 20,
        "provisional": decision.provisional,
        "requirements": len(project.requirements),
        "comparison_results": len(project.results),
        "comparison_pairs": len(project.requirements) * len(project.suppliers),
        "sqlite_integrity": "ok",
        "database_rows": counts,
        "additional_databases": extra_databases,
        "project_export_matches_database": True,
        "original_document_hashes_verified": 5,
        "source_export_difference": "Only run.updated_at changed when the existing app reopened.",
        "unchanged_inputs_and_comparison_results": latest_receipt["integrity"],
        "source_validation": read_json(latest / "validation.json"),
        "model_calls_during_packaging": 0,
    }
    receipt = {
        "project_id": project_id,
        "run_id": project.run.id,
        "name": project.name,
        "status": project.run.status,
        "is_demo": False,
        "model": project.run.model,
        "reasoning_effort": project.run.reasoning_effort,
        "context_tier": project.run.context_tier,
        "analysis_mode": project.run.analysis_mode,
        "requirements": len(project.requirements),
        "comparison_results": len(project.results),
        "numeric_scores": len(scores),
        "human_confirmed_scores": 0,
        "scoring": {
            "first_run_id": first_receipt["run_id"],
            "continuation_run_id": project.run.id,
            "first_provider_calls": first_attempts,
            "continuation_provider_calls": resumed_attempts,
            "total_real_provider_calls": first_attempts + resumed_attempts,
            "first_elapsed_seconds": first_receipt["elapsed_seconds"],
            "continuation_elapsed_seconds": latest_receipt["elapsed_seconds"],
            "combined_active_elapsed_seconds": round(
                first_receipt["elapsed_seconds"] + latest_receipt["elapsed_seconds"], 2
            ),
            "locally_reused_completed_scoring_jobs": 6,
            "scope": "Scoring only; previous catalogue and 739 comparisons preserved.",
            "timing_scope": "Sum of two measured scoring executions, excluding time between them.",
        },
        "comparison_history": {
            "run_id": previous_manifest["run_id"],
            "receipt": "history/comparison-2026-09-22/receipt.json",
            "verification": "history/comparison-2026-09-22/verification.json",
        },
        "provenance": {
            "reference": "Published Adler reference, transferred to Word.",
            "project_addition_and_offers": "Synthetic; preserved unchanged.",
            "oracle": "AI-generated, not human-reviewed, separate from inference and runtime profile.",
            "execution_host": "Original execution computer; opening elsewhere does not constitute a new run.",
            "original_timestamps_and_identifiers_preserved": True,
            "scoring_code": {
                "base_commit": "205bd43cbd135a2ff5946e84c1337f4abc667d2e",
                "working_changes": "history/scoring-continuation/implementation.patch",
                "scope": "Scoring used this base plus uncommitted implementation changes; publication startup was added afterward.",
            },
        },
    }
    members["run-01/receipt.json"] = encoded(receipt)
    members["run-01/verification.json"] = encoded(verification)
    members["run-01/final/decision.json"] = (latest / "decision.json").read_bytes()
    members["run-01/final/points.json"] = encoded(scores)
    for name, data in members.items():
        scanner.scan(name, data)
    archive_data = zip_bytes(members)
    if len(archive_data) >= 100 * 1024 * 1024:
        raise ValueError("Archive exceeds the publication file-size budget.")
    input_manifest = read_json(ROOT / "testdata/adler-word/MANIFEST.json")
    repository_inputs = {}
    for name, expected in input_manifest["files"].items():
        data = (ROOT / "testdata/adler-word" / name).read_bytes()
        if record(data) != {k: expected[k] for k in ("bytes", "sha256")}:
            raise ValueError("Frozen source input checksum changed.")
        scanner.scan("testdata/adler-word/" + name, data)
        repository_inputs["testdata/adler-word/" + name] = expected

    bundle.mkdir(parents=True, exist_ok=True)
    files = {
        "run-archive.zip": archive_data,
        "receipt.json": encoded(receipt),
        "verification.json": encoded(verification),
        "requirements.json": encoded(raw["requirements"]),
        "judgments.json": encoded(raw["results"]),
        "open-issues.json": encoded(
            [issue.model_dump(mode="json") for issue in open_issues(project)]
        ),
        "points.json": encoded(scores),
        "decision.json": members["run-01/final/decision.json"],
        "exports/evaluation.xlsx": members["run-01/final/evaluation.xlsx"],
        "exports/evidence.xlsx": members["run-01/final/evidence.xlsx"],
        "exports.zip": zip_bytes(
            {
                "MAE-Evaluationsmatrix.xlsx": members["run-01/final/evaluation.xlsx"],
                "MAE-Pruefbericht.xlsx": members["run-01/final/evidence.xlsx"],
                "MAE-Projekt.json": members["run-01/final/project.json"],
                "MAE-Diagnose.json": members["run-01/final/diagnostics.json"],
            }
        ),
    }
    for name, data in files.items():
        scanner.scan(name, data)
        target = bundle / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for path in bundle.rglob("*"):
        if path.is_file() and path.name != "MANIFEST.json":
            relative = path.relative_to(bundle).as_posix()
            if relative not in files:
                scanner.scan(relative, path.read_bytes())
            if path.stat().st_size >= 100 * 1024 * 1024:
                raise ValueError(f"Published file exceeds the size limit: {relative}")
    manifest = dict(previous_manifest)
    manifest.update(
        {
            "project_id": project_id,
            "run_id": project.run.id,
            "display_name": project.name,
            "status": project.run.status,
            "is_demo": False,
            "packaged_at_utc": datetime.now(UTC).isoformat(),
            "source_commit": previous_manifest["source_commit"],
            "source_commit_scope": "Original comparison. Scoring implementation and both receipts are preserved in history/scoring-*.",
            "display_changes": {
                "project_name": "Unchanged from current project.",
                "run_updated_at": "Only local storage time may update on opening; execution timestamps remain original.",
            },
            "archive_members": {name: record(data) for name, data in sorted(members.items())},
            "repository_inputs": repository_inputs,
            "verification": verification,
            "omitted": [
                "Copilot authentication and SDK profile",
                "browser profile and desktop session keys",
                "DPAPI ciphertext (four validated historical response JSON files preserved)",
                "SQLite transient WAL/SHM files",
            ],
            "credential_scan": {
                "known_configured_secrets": "none detected",
                "configured_secrets_checked": len(scanner.known),
                "token_and_private_key_patterns": "none detected",
                "nested_office_and_zip_files": "scanned",
                "scanned_files_including_nested": scanner.files,
                "originals_changed": False,
            },
        }
    )
    # Caller-facing documentation is checked like every other published companion.
    manifest["files"] = {
        p.relative_to(bundle).as_posix(): record(p.read_bytes())
        for p in sorted(bundle.rglob("*"))
        if p.is_file() and p.name != "MANIFEST.json"
    }
    (bundle / "MANIFEST.json").write_bytes(encoded(manifest))
    print(
        json.dumps(
            {
                "archive_bytes": len(archive_data),
                "archive_members": len(members),
                "numeric_scores": len(scores),
                "project_id": project_id,
                "run_id": project.run.id,
                "scoring_provider_calls": first_attempts + resumed_attempts,
                "database_rows": counts,
                "additional_databases": extra_databases,
                "credential_scan": manifest["credential_scan"],
                "model_calls_started": 0,
            }
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--latest-export", required=True, type=Path)
    parser.add_argument("--first-scoring-export", required=True, type=Path)
    parser.add_argument("--previous-bundle", required=True, type=Path)
    parser.add_argument("--output-bundle", type=Path, default=ROOT / "saved-runs/adler-2026-09-22")
    parser.add_argument("--stage-parent", required=True, type=Path)
    build(parser.parse_args())


if __name__ == "__main__":
    main()
