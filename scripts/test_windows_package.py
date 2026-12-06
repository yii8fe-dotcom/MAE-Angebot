"""Exercise the real EXE with isolated user data and no developer tools on PATH."""

import argparse
import asyncio
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class RunningPackage:
    def __init__(self, executable, profile, *, gui=False):
        env = os.environ.copy()
        for key in tuple(env):
            if key.startswith(("PYTHON", "COPILOT", "UV_", "MAE_", "MEA_")) or key in (
                "GH_TOKEN",
                "GITHUB_TOKEN",
            ):
                env.pop(key, None)
        env["PATH"] = str(Path(os.environ["SYSTEMROOT"]) / "System32")
        self.args = [str(executable), "--profile-dir", str(profile), "--no-browser"]
        if not gui:
            self.args.append("--headless")
        self.env, self.profile = env, profile
        self.process = subprocess.Popen(self.args, cwd=profile.parent, env=env)
        self.http = None
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise AssertionError(f"Package exited during startup: {self.process.returncode}")
            try:
                self.state = json.loads((profile / "instance.json").read_text(encoding="utf-8"))
                if self.state["pid"] != self.process.pid:
                    time.sleep(0.1)
                    continue
                self.base = f"http://127.0.0.1:{self.state['port']}"
                self.http = httpx.Client(base_url=self.base, trust_env=False, timeout=60)
                health = self.http.get("/api/health")
                if health.json().get("desktop_instance") == self.state["instance_id"]:
                    break
            except (OSError, ValueError, httpx.HTTPError):
                pass
            time.sleep(0.1)
        else:
            self.process.terminate()
            raise AssertionError("Package did not become ready")
        assert self.http.get("/api/projects").status_code == 403
        self.html = self.http.get(f"/desktop/open/{self.state['key']}", follow_redirects=True)
        self.html.raise_for_status()

    def json(self, method, path, **kwargs):
        response = self.http.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    def stop(self):
        if self.process.poll() is None:
            try:
                self.json("POST", "/api/desktop/action/stop")
                self.process.wait(timeout=25)
            except (httpx.HTTPError, subprocess.TimeoutExpired):
                self.process.terminate()
                self.process.wait(timeout=10)
                raise
        if self.http:
            self.http.close()
        assert self.process.returncode == 0
        assert not (self.profile / "instance.json").exists()


def wait_project(app, identifier, predicate, timeout=35):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        project = app.json("GET", f"/api/projects/{identifier}")
        if predicate(project):
            return project
        if project["run"]["status"] == "failed":
            raise AssertionError("Project failed")
        time.sleep(0.1)
    raise AssertionError("Project did not reach the expected state")


def package_diagnosis_job():
    from app.application.analysis.prompts.prompt_registry import (
        SYSTEM,
        SYSTEM_POLICY_VERSION,
        prompt_version,
    )
    from app.application.analysis.retrieval import fingerprint
    from app.application.analysis.tasks.structured_tasks import (
        TaskBudget,
        job_key,
        make_prompt,
        prompt_schema,
    )
    from app.domain.evidence_models import EvidenceJob, ReferenceResponse

    data = {"source_fragments": []}
    budget = TaskBudget(32000, 16000, 4096)
    prompt = make_prompt("reference", "Offline package fixture", data, ReferenceResponse, budget)
    options = {"reasoning_effort": None, "context_tier": "default"}
    key = job_key("reference", "auto", options, prompt, budget.strategy, budget.output_policy)
    return EvidenceJob(
        id="reference:" + key,
        kind="reference",
        status="failed",
        fingerprint=key,
        prompt=prompt,
        model="auto",
        **options,
        task_version=prompt_version("reference"),
        system_policy_version=SYSTEM_POLICY_VERSION,
        budget_strategy=budget.strategy,
        output_budget_policy=budget.output_policy,
        output_schema_hash=fingerprint(prompt_schema(ReferenceResponse)),
        source_fingerprint=fingerprint(data),
        prompt_sha256=fingerprint([SYSTEM, prompt]),
    )


def verify_job_diagnosis(executable, profile):
    """Exercise frozen imports, real DPAPI and read-only validation without a model call."""
    from app.infrastructure.diagnostics.diagnostic_capture import (
        CAPTURE_ENV,
        capture_invalid_response,
    )

    directory = profile / "data"
    directory.mkdir(parents=True)
    project_id = str(uuid4())
    job = package_diagnosis_job()
    database = directory / "projects.sqlite3"
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE projects(id TEXT PRIMARY KEY, payload TEXT)")
        connection.execute("CREATE TABLE evidence_jobs(project_id TEXT, id TEXT, payload TEXT)")
        connection.execute(
            "INSERT INTO projects VALUES(?,?)", (project_id, '{"run":{"status":"running"}}')
        )
        connection.execute(
            "INSERT INTO evidence_jobs VALUES(?,?,?)", (project_id, job.id, job.model_dump_json())
        )
        connection.commit()
    finally:
        connection.close()
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    prior = os.environ.get(CAPTURE_ENV)
    try:
        os.environ[CAPTURE_ENV] = "1"
        capture = asyncio.run(
            capture_invalid_response(
                directory,
                project_id,
                job,
                '{"complete":true,"private":"PACKAGE_PRIVATE_FIXTURE",',
                failure_stage="json",
            )
        )
    finally:
        if prior is None:
            os.environ.pop(CAPTURE_ENV, None)
        else:
            os.environ[CAPTURE_ENV] = prior
    assert capture["status"] == "captured", capture
    checks = {}
    for action, expected in (("inspect", 0), ("validate", 2)):
        result_path = profile.parent / (profile.name + "-" + action + ".json")
        args = [
            str(executable),
            "--job-diagnosis",
            action,
            "--profile-dir",
            str(profile),
            "--project-id",
            project_id,
            "--job-id",
            job.id,
            "--result",
            str(result_path),
        ]
        if action == "validate":
            args.extend(["--capture-id", capture["capture_id"]])
        completed = subprocess.run(args, timeout=45, check=False)
        assert completed.returncode == expected, (action, completed.returncode)
        text = result_path.read_text(encoding="utf-8")
        result = json.loads(text)
        assert "PACKAGE_PRIVATE_FIXTURE" not in text
        assert result["checkpoint_writes"] is False
        assert (
            result["application_build"]["sha256"]
            == hashlib.sha256(executable.read_bytes()).hexdigest()
        )
        if action == "validate":
            assert result["validation"]["validation"]["details"][0]["rule"] == "json_invalid"
        checks["frozen_job_" + action] = True
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    return {**checks, "job_diagnosis_preserves_database": True, "local_dpapi_capture": True}


def verify(executable: Path, report: Path, live_env: Path | None):
    profile = ROOT / ".local/windows-tests" / f"Prüfung mit Leerzeichen {uuid4().hex[:10]}"
    profile.parent.mkdir(parents=True, exist_ok=True)
    checks = {}
    current = None
    try:
        current = RunningPackage(executable, profile)
        checks["authenticated_loopback"] = current.json("GET", "/api/desktop/status")["desktop"]
        assert "MAE" in current.html.text
        for path in re.findall(r'(?:src|href)="(/assets/[^"?]+)', current.html.text):
            asset = current.http.get(path)
            assert asset.status_code == 200 and len(asset.content) > 100
        checks["frontend_assets"] = True
        connection = current.json("POST", "/api/copilot/check")
        assert connection["configured"] is False
        checks["no_inherited_credentials"] = True
        duplicate = subprocess.run(
            current.args, cwd=profile.parent, env=current.env, timeout=25, check=False
        )
        assert duplicate.returncode == 0
        assert json.loads((profile / "instance.json").read_text())["pid"] == current.process.pid
        checks["single_instance"] = True
        demo = current.json("POST", "/api/projects/demo")
        identifier = demo["id"]
        current.json("POST", f"/api/projects/{identifier}/start", json={"mode": "demo"})
        wait_project(current, identifier, lambda p: len(p["results"]) >= 2)
        current.json("POST", f"/api/projects/{identifier}/control", json={"action": "pause"})
        paused = wait_project(current, identifier, lambda p: p["run"]["status"] == "paused")
        current.json("POST", f"/api/projects/{identifier}/start", json={"mode": "demo"})
        wait_project(current, identifier, lambda p: len(p["results"]) > len(paused["results"]))
        current.stop()
        current = RunningPackage(executable, profile)
        restored = current.json("GET", f"/api/projects/{identifier}")
        assert restored["run"]["status"] == "paused"
        assert len(restored["results"]) >= len(paused["results"])
        checks["pause_shutdown_and_restore"] = True
        current.json("POST", f"/api/projects/{identifier}/start", json={"mode": "demo"})
        complete = wait_project(current, identifier, lambda p: p["run"]["status"] == "completed")
        assert len(complete["results"]) == 48
        checks["complete_demo_results"] = 48
        export = current.http.get(f"/api/projects/{identifier}/export")
        export.raise_for_status()
        workbook = load_workbook(io.BytesIO(export.content))
        assert workbook["Bewertungen und Belege"].max_row >= 49
        workbook.close()
        checks["excel_export"] = True
        current.stop()
        current = None
        checks.update(
            verify_job_diagnosis(executable, profile.with_name(profile.name + " Jobdiagnose"))
        )
        if live_env:
            from dotenv import dotenv_values

            from app.adapters.inbound.desktop.desktop_settings import SettingsStore

            token = dotenv_values(live_env).get("COPILOT_GITHUB_TOKEN")
            assert token, "No explicit test credential configured"
            SettingsStore(profile).save(token)
            assert token not in (profile / "settings.json").read_text()
            current = RunningPackage(executable, profile)
            connection = current.json("POST", "/api/copilot/check")
            assert connection["connected"], connection["message"]
            assert "gpt-5.6-luna" in {model["id"] for model in connection["models"]}
            checks["live_copilot_connection"] = True
            checks["available_model_choices"] = len(connection["models"])
            message = current.json(
                "POST",
                f"/api/projects/{identifier}/chat/messages",
                json={
                    "request_id": str(uuid4()),
                    "model": "gpt-5.6-luna",
                    "reasoning_effort": "low",
                    "question": "Welche Anforderung beschreibt REQ-001? Nenne nur ihre Kennung und ihren Wortlaut mit einem Quellenbeleg.",
                },
            )
            deadline = time.monotonic() + 190
            while time.monotonic() < deadline:
                state = current.json("GET", f"/api/projects/{identifier}/chat")
                messages = state.get("conversation", {}).get("messages", [])
                response = next((m for m in messages if m["id"] == message["id"]), None)
                if response and response["status"] != "running":
                    assert response["status"] == "completed", response.get("error")
                    assert response["citations"]
                    checks["live_chat_model"] = "gpt-5.6-luna"
                    checks["live_chat_validated_citations"] = len(response["citations"])
                    break
                time.sleep(0.5)
            else:
                raise AssertionError("Live chat timed out")
            current.stop()
            current = None
        report.write_text(
            json.dumps({"ok": True, "executable": str(executable), "checks": checks}, indent=2),
            encoding="utf-8",
        )
        print(json.dumps({"ok": True, "checks": checks}), flush=True)
    finally:
        if current:
            current.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--live-env", type=Path)
    options = parser.parse_args()
    verify(options.executable.resolve(), options.report.resolve(), options.live_env)
