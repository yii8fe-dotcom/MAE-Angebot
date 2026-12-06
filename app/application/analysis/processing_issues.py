"""Durable failures of individual processing units, separate from supplier judgments."""

import json
from contextlib import contextmanager
from contextvars import ContextVar

from app.application.analysis.retrieval import fingerprint
from app.domain.evidence_models import ProcessingIssue

_deferred = ContextVar("deferred_completion_units", default=None)
_pending_plan_resolutions = ContextVar("pending_plan_resolutions", default=None)


@contextmanager
def completion_retry(remaining):
    # Scoped to this run's tasks. A later manual resume gets its ordinary retry policy.
    token = _deferred.set({i.id: i.input_fingerprint for i in remaining if not i.retryable})
    try:
        yield
    finally:
        _deferred.reset(token)


def deferred_unit(phase, unit_key, input_fingerprint=None):
    deferred = _deferred.get()
    if not deferred:
        return False
    identifier = issue_key(phase, unit_key)
    return identifier in deferred and deferred[identifier] == input_fingerprint


def deferred_response(job):
    return _deferred.get() is not None and not retryable_failure(job)


def issue_key(phase, unit_key):
    return "issue-" + fingerprint([phase, unit_key])[:24]


def open_issues(project, phase=None, *, include_warnings=False):
    states = {"blocked", "failed", "warning"} if include_warnings else {"blocked", "failed"}
    return [
        i
        for i in tuple(project.analysis.processing_issues.values())
        if (phase is None or i.phase == phase) and i.status in states
    ]


def retryable_failure(error):
    """Only a rejected answer or a transient provider failure merits another pass."""
    if getattr(error, "provider_failure_reason", None):
        return error.recoverable_for_item
    if getattr(error, "provider_output_incomplete", False):
        return False
    return getattr(error, "response_failure_reason", None) in {
        "json_invalid",
        "schema_invalid",
        "source_validation",
        "model_incomplete",
        "condition_incomplete",
    } or getattr(error, "context_lost", False)


@contextmanager
def resolve_issues_after_planning(project):
    """Keep whole-document failures open while the structurer works on a replacement."""
    pending = set()
    token = _pending_plan_resolutions.set(pending)
    try:
        yield
    finally:
        _pending_plan_resolutions.reset(token)
        for document_id in pending:
            if document_id in project.analysis.document_plans:
                resolve_issue(project, "document_structuring", document_id)


def resolve_issue(project, phase, unit_key):
    prior = project.analysis.processing_issues.get(issue_key(phase, unit_key))
    if prior:
        pending = _pending_plan_resolutions.get()
        if (
            pending is not None
            and phase == "document_structuring"
            and unit_key == prior.document_id
        ):
            pending.add(unit_key)
        else:
            prior.status = "resolved"


def note_issue(
    project,
    phase,
    unit_key,
    *,
    error=None,
    job=None,
    reason=None,
    blocked=False,
    warning=False,
    dependencies=(),
    validation_feedback=None,
    **target,
):
    job_id = job.id if job else getattr(error, "_response_job_id", None)
    job = job or project.analysis.jobs.get(job_id)
    # Persist only code-owned, safe reasons, never arbitrary provider/source prose.
    reason = reason or {
        "json_invalid": "Antwort konnte nicht als JSON eingelesen werden.",
        "schema_invalid": "Antwort verletzt die vereinbarten Feldregeln.",
        "source_validation": "Quellen- oder Zuordnungsprüfung nicht bestanden.",
        "invalid_scoring_input": "Die Quelldaten der Punktevergabe sind ungültig.",
        "model_incomplete": "Das Modell hat den Auftrag nicht vollständig bearbeitet.",
        "condition_incomplete": "Die Anforderung wurde nicht vollständig geprüft.",
        "output_incomplete": "Der Provider meldet eine unvollständige Antwort.",
        "output_budget": "Die Antwort überschreitet die erlaubte Ausgabegrenze.",
        "request_timeout": "Der Modellaufruf hat nach begrenzten Wiederholungen das Zeitlimit überschritten.",
        "transport_interrupted": "Die Verbindung zu GitHub Copilot wurde wiederholt unterbrochen.",
        "request_throttled": "Der Provider hat die Anfrage nach ausgeschöpften Wiederholungen begrenzt.",
        "request_unavailable": "Der Provider war nach ausgeschöpften Wiederholungen nicht verfügbar.",
    }.get(
        getattr(error, "response_failure_reason", None)
        or getattr(error, "provider_failure_reason", None),
        "Arbeitspaket konnte nicht gültig verarbeitet werden.",
    )
    identifier = issue_key(phase, unit_key)
    prior = project.analysis.processing_issues.get(identifier)
    attempts = getattr(error, "response_attempts", 0)
    ancestor, visited = job, set()
    while ancestor and ancestor.id not in visited:
        visited.add(ancestor.id)
        attempts += ancestor.attempts
        if ancestor.session_id:
            break
        try:
            parent_id = (
                json.loads(ancestor.prompt)
                .get("source_data", {})
                .get("_validation_retry", {})
                .get("parent_job")
            )
        except (ValueError, TypeError):
            parent_id = None
        ancestor = project.analysis.jobs.get(parent_id)
    if validation_feedback is None:
        validation_feedback = (
            job.validation_feedback if job else getattr(error, "validation_feedback", [])
        )
    project.analysis.processing_issues[identifier] = ProcessingIssue(
        id=identifier,
        phase=phase,
        unit_key=unit_key,
        status="warning" if warning else "blocked" if blocked else "failed",
        retryable=not warning and retryable_failure(error if error is not None else job),
        reason=reason,
        job_id=job_id,
        attempts=attempts,
        validation_feedback=validation_feedback,
        dependencies=list(dependencies),
        **target,
    )
    # Repeated starts do not erase the accumulated attempt history.
    if prior and (job is None or job.session_id):
        project.analysis.processing_issues[identifier].attempts += prior.attempts
    return identifier
