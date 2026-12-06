import asyncio
import os
import subprocess
import sys
from pathlib import Path

from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
from app.domain.evidence_models import CriteriaMappingResponse


def test_process_crash_reuses_completed_job_and_retries_uncommitted_job(tmp_path):
    script = tmp_path / "crashing_worker.py"
    script.write_text(
        """
import asyncio, os, sys
from pathlib import Path
from app.domain.evidence_models import CriteriaMappingResponse
from app.adapters.outbound.copilot.copilot_models import resolve_budgets
from app.domain.models import Project, Run
from app.adapters.outbound.persistence.store import ProjectStore
from app.application.analysis.tasks.structured_tasks import StructuredTaskRunner
class Model:
    async def run_structured_task(self, kind, payload, *args):
        if payload["index"] == 2:
            os._exit(19)
        return {"complete": True, "rows": []}
async def main():
    store = ProjectStore(Path(sys.argv[1]))
    budgets = resolve_budgets({"context_tokens": 200000, "max_output_tokens": 64000})
    project = Project(id="crash", name="Crash test", is_demo=False, documents=[], requirements=[], suppliers=[], run=Run(status="running", model="fixture", **budgets))
    runner = StructuredTaskRunner(project, Model(), store)
    for index in (1, 2):
        await runner.run("test", "Crash checkpoint", {"index": index}, CriteriaMappingResponse)
asyncio.run(main())
""",
        encoding="utf-8",
    )
    environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
    completed = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "data")],
        env=environment,
        timeout=20,
        check=False,
        capture_output=True,
    )
    assert completed.returncode == 19
    store = ProjectStore(tmp_path / "data")
    project = store.get("crash")
    assert project.run.status == "paused"
    assert sorted(j.status for j in project.analysis.jobs.values()) == ["cancelled", "completed"]
    cancelled = next(j for j in project.analysis.jobs.values() if j.status == "cancelled")
    assert "Serverunterbrechung" in cancelled.error and cancelled.result is None

    class Model:
        calls = 0

        async def run_structured_task(self, kind, payload, *_):
            self.calls += 1
            assert payload["index"] == 2
            return {"complete": True, "rows": []}

    async def resume():
        project.run.status = "running"
        project.run.text_concurrency = 2
        model = Model()
        runner = StructuredTaskRunner(project, model, store)
        await runner.map(
            [1, 2, 2],
            lambda i: runner.run("test", "Crash checkpoint", {"index": i}, CriteriaMappingResponse),
        )
        assert model.calls == 1
        recovered = ProjectStore(tmp_path / "data").get(project.id)
        assert len(recovered.analysis.jobs) == 2
        assert all(j.status == "completed" for j in recovered.analysis.jobs.values())
        assert sorted(j.attempts for j in recovered.analysis.jobs.values()) == [1, 2]

    asyncio.run(resume())
