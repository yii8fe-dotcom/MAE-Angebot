from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from ..copilot_adapter import configured
from ..models import ActionRequest, Assessment, Evidence, Result, StartRequest, now
from ..project_changes import editable, record_change
from ..prompts import SYSTEM_PROMPT, build_prompt, validate_assessment
from ..response_validation import RequiredText
from ..retrieval import review_source_fingerprint

router = APIRouter()


@router.post("/api/projects/{project_id}/start")
async def start(project_id: str, body: StartRequest, request: Request):
    project = request.app.state.store.get(project_id)
    if body.mode == "copilot" and not configured():
        raise ValueError(
            "GitHub Copilot ist noch nicht konfiguriert. Bitte zuerst den Zugang unter 'Copilot verbinden' prüfen."
        )
    request.app.state.engine.start(project, body)
    return project


@router.post("/api/projects/{project_id}/control")
async def control(project_id: str, body: ActionRequest, request: Request):
    project = request.app.state.store.get(project_id)
    await request.app.state.engine.control(project, body.action)
    return project


@router.get("/api/projects/{project_id}/prompt")
def prompt(project_id: str, requirement_id: str, supplier_id: str, request: Request):
    project = request.app.state.store.get(project_id)
    if not any(r.id == requirement_id for r in project.requirements) or not any(
        s.id == supplier_id for s in project.suppliers
    ):
        raise HTTPException(404, "Anforderung oder Lieferant nicht gefunden.")
    if project.run.analysis_mode == "catalogue_batched":
        from ..prompt_registry import SYSTEM

        traces = []
        for session in project.analysis.comparison_sessions.values():
            if session.supplier_id != supplier_id:
                continue
            jobs = [project.analysis.jobs[i] for i in session.job_ids if i in project.analysis.jobs]
            related = [
                index for index, job in enumerate(jobs) if requirement_id in job.requirement_ids
            ]
            if not related:
                continue
            messages = []
            for job in jobs[: max(related) + 1]:
                messages.append({"role": "user", "content": job.prompt, "job_id": job.id})
                if job.response_text:
                    messages.append(
                        {"role": "assistant", "content": job.response_text, "job_id": job.id}
                    )
            traces.append({"session_id": session.id, "messages": messages})
        return {
            "system": SYSTEM,
            "version": project.analysis.version,
            "sessions": traces,
            "prompt": "\n\n".join(
                f"Session {trace['session_id']}\n"
                + "\n\n".join(
                    f"{m['role']} · {m['job_id']}\n{m['content']}" for m in trace["messages"]
                )
                for trace in traces
            )
            or "Noch kein gespeicherter Vergleichsaufruf für diese Anforderung.",
        }
    if project.analysis.jobs or project.matrix:
        from ..structured_tasks import SYSTEM

        ids = {
            record.job_id
            for record in project.analysis.coverage.values()
            if record.requirement_id == requirement_id and record.supplier_id == supplier_id
        }
        jobs = [job for key, job in project.analysis.jobs.items() if key in ids]
        return {
            "system": SYSTEM,
            "prompt": "\n\n".join(getattr(job, "prompt", "") for job in jobs)
            or "Die begrenzten Quellenpakete entstehen nach vollständiger Dokumenterfassung. Noch kein gespeicherter Prüfschritt für diese Anforderung.",
            "version": project.analysis.version,
        }
    return {
        "system": SYSTEM_PROMPT,
        "prompt": build_prompt(project, requirement_id, supplier_id),
        "version": "mea-v1",
    }


class ReviewRequest(Assessment):
    requirement_id: str
    supplier_id: str
    reviewer: str = Field(min_length=1, max_length=120)
    evidence: list[Evidence]
    rationale: RequiredText
    clarification: str = ""


@router.put("/api/projects/{project_id}/results/review")
def review(project_id: str, body: ReviewRequest, request: Request):
    store = request.app.state.store
    previous = store.get(project_id)
    editable(previous)
    requirement = next((r for r in previous.requirements if r.id == body.requirement_id), None)
    if not requirement or not any(s.id == body.supplier_id for s in previous.suppliers):
        raise ValueError("Anforderung oder Lieferant wurde nicht gefunden.")
    if not body.reviewer.strip():
        raise ValueError("Bitte den Namen der prüfenden Person angeben.")
    validate_assessment(body, previous, body.supplier_id)
    updated = previous.model_copy(deep=True)
    prior = next(
        (
            r
            for r in previous.results
            if r.requirement_id == body.requirement_id and r.supplier_id == body.supplier_id
        ),
        None,
    )
    result = Result(
        **body.model_dump(),
        mode=prior.mode if prior else "copilot",
        model=prior.model if prior else "human-review",
        reviewed_at=now(),
        input_fingerprint=prior.input_fingerprint if prior else "",
        review_source_fingerprint=review_source_fingerprint(
            previous, body.requirement_id, body.supplier_id
        ),
        prompt_version=prior.prompt_version if prior else "human-review-v1",
    )
    updated.results = [
        r
        for r in updated.results
        if (r.requirement_id, r.supplier_id) != (result.requirement_id, result.supplier_id)
    ] + [result]
    if updated.matrix:
        affected = set(requirement.criterion_ids)
        for score in updated.matrix.scores:
            if score.criterion_id in affected:
                score.confirmed = False
    return record_change(store, previous, updated, f"Fachliche Prüfung: {body.reviewer.strip()}")


@router.get("/api/projects/{project_id}/revisions")
def revisions(project_id: str, request: Request):
    return request.app.state.store.revisions(project_id)


@router.get("/api/projects/{project_id}/revisions/{revision}")
def revision(project_id: str, revision: int, request: Request):
    return request.app.state.store.revision(project_id, revision)
