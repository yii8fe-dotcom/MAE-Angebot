from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import Field

from app.adapters.inbound.api.connection import has_profile_consent, remember_consent
from app.adapters.outbound.copilot.connection_test import connection_test
from app.adapters.outbound.copilot.copilot_adapter import configured
from app.application.analysis.prompts.prompts import SYSTEM_PROMPT, build_prompt
from app.application.analysis.retrieval import review_source_fingerprint
from app.application.workflow.project_changes import editable, record_change
from app.domain.assessment_validation import validate_assessment
from app.domain.models import ActionRequest, Assessment, Evidence, Result, StartRequest, now
from app.infrastructure.response_validation import RequiredText

router = APIRouter()


@router.post("/api/projects/{project_id}/start")
async def start(project_id: str, body: StartRequest, request: Request):
    request.app.state.store.get(project_id)
    if body.mode == "copilot" and not configured():
        raise ValueError(
            "GitHub Copilot ist noch nicht konfiguriert. Bitte zuerst den Zugang unter 'Copilot verbinden' prüfen."
        )
    # A just-paused run may still be closing its SDK client.
    await request.app.state.engine.settle()
    project = request.app.state.store.get(project_id)
    # No await between this check and engine.start(): admission is atomic on the loop.
    test = connection_test.task
    if body.mode == "copilot" and test is not None and not test.done():
        raise HTTPException(409, "Ein Verbindungstest läuft. Bitte die Analyse danach starten.")
    if body.mode == "copilot" and body.consent:
        if body.consent_scope == "profile" and not has_profile_consent(request):
            raise HTTPException(
                412, "Bitte die Übertragung an den aktuellen Copilot-Zugang erneut freigeben."
            )
        if body.consent_scope == "remember":
            remember_consent(request)
    request.app.state.engine.start(project, body)
    return project


@router.post("/api/projects/{project_id}/start-preview")
def start_preview(project_id: str, body: StartRequest, request: Request):
    """What a start with these settings keeps and assesses again; nothing is changed."""
    from app.application.workflow.engine import start_impact

    return start_impact(request.app.state.store.get(project_id), body)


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
        from app.application.analysis.prompts.prompt_registry import SYSTEM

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
        from app.application.analysis.tasks.structured_tasks import SYSTEM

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
    # "<created_at>|<reviewed_at or ''>" of the result the reviewer saw, "" if none.
    # None keeps older clients working without the concurrency check.
    expected_result_stamp: str | None = Field(default=None, max_length=200)
    # Exact requirement text the reviewer saw; detects changes while no result existed.
    expected_requirement_text: str | None = None


def result_stamp(result):
    return f"{result.created_at}|{result.reviewed_at or ''}" if result else ""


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
    if (
        body.expected_result_stamp is not None and body.expected_result_stamp != result_stamp(prior)
    ) or (
        body.expected_requirement_text is not None
        and body.expected_requirement_text != requirement.text
    ):
        raise HTTPException(
            409,
            "Die Bewertung wurde zwischenzeitlich geändert. Bitte die Ansicht neu laden und erneut prüfen.",
        )
    result = Result(
        **body.model_dump(exclude={"expected_result_stamp", "expected_requirement_text"}),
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
def revision(project_id: str, revision: Annotated[int, Path(ge=1, le=2**63 - 1)], request: Request):
    return request.app.state.store.revision(project_id, revision)
