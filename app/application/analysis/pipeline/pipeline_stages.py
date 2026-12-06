"""Durable semantic completion receipts; historical jobs remain independently reusable."""

import time

from app.application.analysis.processing_issues import open_issues
from app.application.analysis.retrieval import fingerprint
from app.domain.evidence_models import StageRecord
from app.domain.models import now


async def run_stage(
    project, runner, name, inputs, operation, output, dependencies=None, *, completion_flag=None
):
    dependencies = dependencies or {}
    identity = fingerprint([name, inputs, dependencies])
    runner.assert_current()
    prior = project.analysis.stages.get(name)
    if (
        prior
        and prior.status == "completed"
        and not open_issues(project, name)
        and prior.fingerprint == identity
        and prior.output_fingerprint == fingerprint(output())
        and all(
            key in project.analysis.jobs
            and project.analysis.jobs[key].status == "completed"
            and fingerprint(project.analysis.jobs[key].result) == receipt
            for key, receipt in prior.jobs.items()
        )
    ):
        project.analysis.metrics["stage_cache_hits"] = (
            project.analysis.metrics.get("stage_cache_hits", 0) + 1
        )
        if completion_flag and not getattr(project.analysis, completion_flag):
            setattr(project.analysis, completion_flag, True)
            runner.save()
        return True
    started = time.perf_counter()
    first_job = len(runner.used_jobs)
    prior_issues = open_issues(project, name, include_warnings=True)
    project.analysis.stages[name] = StageRecord(fingerprint=identity, dependencies=dependencies)
    if not await operation():
        return False
    runner.assert_current()
    # A complete traversal republishes outstanding failures. Replanning can remove
    # a unit altogether, for example when a recovered page changes the source groups.
    for old in prior_issues:
        if (
            project.analysis.processing_issues.get(old.id) is old
            and old.id not in runner.deferred_issues
        ):
            old.status = "resolved"
    issues = [issue.id for issue in open_issues(project, name)]
    for dependency in dependencies:
        previous = project.analysis.stages.get(dependency)
        if previous and previous.status == "partial":
            issues.extend(previous.issue_ids)
    issues = sorted(
        i
        for i in set(issues)
        if project.analysis.processing_issues[i].status in ("failed", "blocked")
    )
    source_role = {"reference_extraction": "reference", "offer_claim_extraction": "offer"}.get(name)
    if source_role:
        documents = {d.id: d for d in project.documents}
        issues = [
            identifier
            for identifier in issues
            if not (
                documents.get(project.analysis.processing_issues[identifier].document_id)
                and documents[project.analysis.processing_issues[identifier].document_id].kind
                != source_role
            )
        ]
    project.analysis.stages[name] = StageRecord(
        fingerprint=identity,
        dependencies=dependencies,
        status="partial" if issues else "completed",
        issue_ids=issues,
        output_fingerprint=fingerprint(output()),
        completed_at=now(),
        runtime_seconds=time.perf_counter() - started,
        jobs={
            key: fingerprint(project.analysis.jobs[key].result)
            for key in runner.used_jobs[first_job:]
        },
    )
    if completion_flag:
        setattr(project.analysis, completion_flag, not issues)
    runner.save()
    return True
