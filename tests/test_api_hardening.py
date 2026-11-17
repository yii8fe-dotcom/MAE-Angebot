"""Regression tests for storage, run-control and HTTP boundary hardening."""

import asyncio
import sqlite3
import time
from types import SimpleNamespace

import pytest

from app import engine as engine_module
from app.demo import create_demo, demo_assessment
from app.desktop_bridge import DesktopBridge
from app.desktop_settings import SettingsStore
from app.engine import Engine
from app.evidence_models import EvidenceJob
from app.models import StartRequest
from app.project_changes import record_change
from app.project_view import comparison_diagnostics, comparison_progress, project_view
from app.store import ProjectStore

# --- Legacy JSON import -------------------------------------------------------------


def test_legacy_import_never_overwrites_sqlite_state_or_blocks_startup(tmp_path):
    store = ProjectStore(tmp_path)
    project = create_demo()
    project.name = "Original"
    store.save(project)
    stale = project.model_dump_json()
    # Downloads saved into the data folder: project export, revision and diagnostics.
    (tmp_path / "MAE-Projekt.json").write_text(stale, encoding="utf-8")
    (tmp_path / "MAE-Version-1.json").write_text(stale, encoding="utf-8")
    (tmp_path / "MAE-Diagnose.json").write_text('{"schema_version": 3}', encoding="utf-8")
    (tmp_path / "broken.json").write_bytes(b"\xff\xfe not json")
    current = store.get(project.id).model_copy(deep=True)
    current.name = "Edited later"
    current.revision = 7
    store.save(current)

    for _ in range(2):
        restarted = ProjectStore(tmp_path)
        assert restarted.get(project.id).name == "Edited later"
        assert restarted.get(project.id).revision == 7
        assert list(restarted.projects) == [project.id]


def test_legacy_import_requires_matching_file_name_and_new_project(tmp_path):
    legacy = create_demo()
    other = create_demo()
    (tmp_path / f"{legacy.id}.json").write_text(legacy.model_dump_json(), encoding="utf-8")
    # A file named after one id must not import (or replace) a different project.
    (tmp_path / f"{create_demo().id}.json").write_text(other.model_dump_json(), encoding="utf-8")
    store = ProjectStore(tmp_path)
    assert set(store.projects) == {legacy.id}


# --- Start checkpoint failure -------------------------------------------------------


def test_failed_start_checkpoint_leaves_no_phantom_run_or_partial_archive(tmp_path):
    async def scenario():
        store = ProjectStore(tmp_path)
        project = create_demo()
        project.run.model = "previous-model"  # forces an archived settings change
        project.run.status = "paused"
        store.save(project)
        before = project.model_dump(exclude={"run": {"updated_at"}})
        engine = Engine(store, demo_delay=0)
        real_save = store.save

        def locked(*_args, **_kwargs):
            raise sqlite3.OperationalError("database is locked")

        store.save = locked
        request = StartRequest(mode="copilot", model="new-model", consent=True)
        with pytest.raises(sqlite3.OperationalError):
            engine.start(project, request)
        store.save = real_save
        assert store.get(project.id) is project
        assert project.model_dump(exclude={"run": {"updated_at"}}) == before
        assert project.run.status == "paused"
        assert not any(not task.done() for task in engine.tasks.values())
        assert store.revisions(project.id) == []
        assert ProjectStore(tmp_path).get(project.id).run.status == "paused"

        # A successful start archives the prior revision in the same checkpoint.
        engine.start(project, request)
        assert project.run.status == "running" and project.revision == before["revision"] + 1
        archived = store.revision(project.id, before["revision"])
        assert archived["run"]["model"] == "previous-model"
        await engine.shutdown()

    asyncio.run(scenario())


# --- Resume while the paused run still closes its SDK client ------------------------


def closing_copilot_run(monkeypatch, stop_seconds):
    async def noop(*_args, **_kwargs):
        return None

    async def stop_client(_client):
        await asyncio.sleep(stop_seconds)

    async def models(_client):
        supports = SimpleNamespace(vision=True)
        return {"m": SimpleNamespace(capabilities=SimpleNamespace(supports=supports))}

    async def prepare(project, _client, store):
        while not project.run.pause_requested:
            await asyncio.sleep(0.01)
        project.run.status = "paused"
        store.save(project)
        return False

    for name, value in {
        "new_client": lambda: object(),
        "start_client": noop,
        "stop_client": stop_client,
        "available_models": models,
        "validate_options": lambda *_args: None,
        "model_limits": lambda *_args: {},
        "resolve_budgets": lambda *_args: {},
        "prepare_documents": prepare,
    }.items():
        monkeypatch.setattr(engine_module, name, value)


async def paused_while_closing(store):
    project = create_demo()
    project.is_demo = False
    store.save(project)
    engine = Engine(store)
    request = StartRequest(mode="copilot", model="m", consent=True)
    engine.start(project, request)
    await asyncio.sleep(0.05)
    await engine.control(project, "pause")
    while project.run.status != "paused":
        await asyncio.sleep(0.01)
    assert not engine.tasks[project.id].done()
    return engine, project, request


def test_resume_waits_for_the_paused_run_to_close_its_client(tmp_path, monkeypatch):
    closing_copilot_run(monkeypatch, stop_seconds=0.3)

    async def scenario():
        store = ProjectStore(tmp_path)
        engine, project, request = await paused_while_closing(store)
        await engine.settle(timeout=5)
        engine.start(store.get(project.id), request)
        assert project.run.status == "running"
        await engine.shutdown()

    asyncio.run(scenario())


def test_resume_reports_a_client_that_does_not_close_in_time(tmp_path, monkeypatch):
    closing_copilot_run(monkeypatch, stop_seconds=1.0)

    async def scenario():
        store = ProjectStore(tmp_path)
        engine, project, _request = await paused_while_closing(store)
        with pytest.raises(ValueError, match="noch beendet"):
            await engine.settle(timeout=0.05)
        assert project.run.status == "paused"
        await engine.shutdown()

    asyncio.run(scenario())


def test_settle_does_not_wait_for_an_active_run(tmp_path):
    async def scenario():
        store = ProjectStore(tmp_path)
        project = create_demo()
        engine = Engine(store, demo_delay=0.05)
        engine.start(project, StartRequest(mode="demo"))
        started = time.monotonic()
        await engine.settle(timeout=5)
        assert time.monotonic() - started < 1
        with pytest.raises(ValueError, match="läuft bereits"):
            engine.start(project, StartRequest(mode="demo"))
        await engine.shutdown()

    asyncio.run(scenario())


# --- Review optimistic concurrency ---------------------------------------------------


def completed_demo(client):
    client.app.state.engine.demo_delay = 0
    project_id = client.get("/api/projects/latest").json()["id"]
    assert (
        client.post(f"/api/projects/{project_id}/start", json={"mode": "demo"}).status_code == 200
    )
    for _ in range(500):
        if client.get(f"/api/projects/{project_id}/progress").json()["status"] != "running":
            break
        time.sleep(0.01)
    return client.get(f"/api/projects/{project_id}").json()


def review_body(result, **changes):
    body = {
        key: result[key]
        for key in (
            "requirement_id",
            "supplier_id",
            "status",
            "rationale",
            "evidence",
            "clarification",
        )
    }
    return {**body, "reviewer": "Prüfer", **changes}


def stamp(result):
    return f"{result['created_at']}|{result['reviewed_at'] or ''}"


def test_stale_review_is_rejected_and_current_review_is_kept(client):
    project = completed_demo(client)
    result = project["results"][0]
    url = f"/api/projects/{project['id']}/results/review"
    seen = stamp(result)
    first = client.put(
        url,
        json=review_body(
            result,
            reviewer="Tab A",
            rationale="A: geprüft",
            expected_result_stamp=seen,
        ),
    )
    assert first.status_code == 200, first.text
    stale = client.put(url, json=review_body(result, reviewer="Tab B", expected_result_stamp=seen))
    assert stale.status_code == 409
    assert stale.json()["detail"] == (
        "Die Bewertung wurde zwischenzeitlich geändert. "
        "Bitte die Ansicht neu laden und erneut prüfen."
    )
    missing = client.put(url, json=review_body(result, expected_result_stamp=""))
    assert missing.status_code == 409
    current = next(
        r
        for r in client.get(f"/api/projects/{project['id']}").json()["results"]
        if (r["requirement_id"], r["supplier_id"])
        == (result["requirement_id"], result["supplier_id"])
    )
    assert current["reviewer"] == "Tab A"
    fresh = client.put(
        url, json=review_body(result, reviewer="Tab B", expected_result_stamp=stamp(current))
    )
    assert fresh.status_code == 200, fresh.text
    # Older clients without a stamp keep the previous behaviour.
    assert client.put(url, json=review_body(result, reviewer="Legacy")).status_code == 200


def test_review_detects_a_requirement_changed_while_no_result_existed(client):
    store = client.app.state.store
    project = store.get(client.get("/api/projects/latest").json()["id"])
    assert not project.results
    requirement, supplier = project.requirements[0], project.suppliers[0]
    seen_text = requirement.text
    # The reviewer opened the empty pair; the requirement then changed on the server.
    updated = project.model_copy(deep=True)
    updated.requirements[0].text = seen_text + " Zusätzlich gilt eine neue Grenze."
    record_change(store, project, updated, "Anforderung geändert")
    url = f"/api/projects/{project.id}/results/review"
    body = {
        **demo_assessment(updated, 0, 0).model_dump(),
        "requirement_id": requirement.id,
        "supplier_id": supplier.id,
        "reviewer": "Prüfer",
        "expected_result_stamp": "",
        "expected_requirement_text": seen_text,
    }
    stale = client.put(url, json=body)
    assert stale.status_code == 409
    assert stale.json()["detail"].startswith("Die Bewertung wurde zwischenzeitlich geändert.")
    assert not store.get(project.id).results
    body["expected_requirement_text"] = updated.requirements[0].text
    accepted = client.put(url, json=body)
    assert accepted.status_code == 200, accepted.text
    assert len(accepted.json()["results"]) == 1


# --- Origin and host allow-lists -----------------------------------------------------


def test_dev_server_origins_are_opt_in_and_never_trusted_by_the_desktop_app(
    client, monkeypatch, tmp_path
):
    dev = {"origin": "http://127.0.0.1:5173"}
    assert client.post("/api/projects/demo", headers=dev).status_code == 403
    assert (
        client.post("/api/projects/demo", headers={"origin": "http://localhost:5173"}).status_code
        == 403
    )
    assert (
        client.post("/api/projects/demo", headers={"origin": "http://127.0.0.1"}).status_code == 200
    )
    monkeypatch.setenv("MAE_DEV_ORIGINS", "1")
    assert client.post("/api/projects/demo", headers=dev).status_code == 200

    bridge = DesktopBridge(SettingsStore(tmp_path), 18191)
    monkeypatch.setattr(client.app.state, "desktop", bridge, raising=False)
    client.get(f"/desktop/open/{bridge.secret}")
    assert client.post("/api/desktop/action/open-data", headers=dev).status_code == 403
    assert client.post("/api/projects/demo", headers=dev).status_code == 403
    assert bridge.commands.empty()
    assert client.post("/api/desktop/action/open-data").status_code == 202


def test_only_loopback_host_names_are_trusted(client):
    assert client.get("/api/health", headers={"host": "testserver"}).status_code == 400
    assert client.get("/api/health", headers={"host": "localhost"}).status_code == 200
    assert client.get("/api/health").status_code == 200


# --- Polling views during a run ------------------------------------------------------


class Intruder:
    """Simulates the event loop inserting journal entries between two Python steps."""

    def __init__(self, target, key="intruder"):
        self.target, self._id, self.fired = target, key, False
        self.status = "completed"
        self.effective_output_limit = None
        self.supplier_id = self.requirement_id = None

    def _insert(self):
        if not self.fired:
            self.fired = True
            self.target[f"published-{len(self.target)}"] = SimpleNamespace(
                id="published",
                session_id=None,
                status="running",
                effective_output_limit=None,
                phase="mapping",
                supplier_id=None,
                requirement_id=None,
            )

    @property
    def id(self):
        self._insert()
        return self._id

    @property
    def session_id(self):
        self._insert()

    @property
    def phase(self):
        self._insert()
        return "mapping"


def batched_project_with_intruder(where="jobs"):
    project = create_demo()
    project.run.analysis_mode = "catalogue_batched"
    jobs = {
        f"comparison_batch:{i}": EvidenceJob(
            id=f"comparison_batch:{i}", kind="comparison_batch", fingerprint=str(i), session_id="s"
        )
        for i in range(3)
    }
    if where == "jobs":
        target = {}
        target["intruder"] = Intruder(target)
        target.update(jobs)
        project.analysis.jobs = target
    else:
        project.analysis.jobs = jobs
        target = {}
        target["intruder"] = Intruder(target)
        project.analysis.processing_issues = target
    return project


def test_progress_and_diagnostic_views_snapshot_journals_mutated_by_the_run():
    diagnostics = comparison_diagnostics(batched_project_with_intruder())
    assert len(diagnostics["calls"]) == 3
    summary = project_view(batched_project_with_intruder(), summary=True)
    assert summary["analysis"]["comparison_progress"]["calls_this_run"] == 0
    assert comparison_progress(batched_project_with_intruder("issues"))["open_pairs"] == 0


# --- Revision path bounds ------------------------------------------------------------


def test_revision_numbers_outside_the_storage_range_are_rejected(client):
    project_id = client.get("/api/projects/latest").json()["id"]
    base = f"/api/projects/{project_id}/revisions/"
    assert client.get(base + "99999999999999999999").status_code == 422
    assert client.get(base + "0").status_code == 422
    assert client.get(base + str(2**63 - 1)).status_code == 404
