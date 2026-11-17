"""Inspect, locally revalidate or replay one stored job without checkpoint writes."""

# Third-party failures must still yield a content-free support result.
# ruff: noqa: BLE001
import asyncio
import json
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import ValidationError

from . import diagnostics, evidence_models
from .diagnostic_capture import CaptureUnavailable, capture_invalid_response, load_capture
from .diagnostic_runtime import application_build_identity
from .prompt_registry import SYSTEM, SYSTEM_POLICY_VERSION, prompt_version
from .provider_probe import (
    CLEANUP_SECONDS,
    STARTUP_SECONDS,
    _deadline,
    _save_result,
    _trace_environment,
)
from .response_validation import json_content
from .retrieval import fingerprint

MAX_JOB_BYTES = 8 * 1024 * 1024
_JOB_ID = re.compile(r"[a-z_]{1,48}:[a-f0-9]{64}")
_KINDS = {
    "document_structuring",
    "document_structure_boundary",
    "reference",
    "reference_context",
    "mapping",
    "mapping_correction",
    "citation_correction",
    "claim_extraction",
    "claim_routing",
    "offer",
    "requirement_conditions",
    "comparison",
    "comparison_resolution",
    "criterion_scoring",
    "positive_safety",
    "test",
}
_RESPONSES = (
    "DocumentStructureResponse",
    "ReferenceResponse",
    "ReferenceContextResponse",
    "MappingResponse",
    "CriteriaMappingResponse",
    "CitationCorrectionResponse",
    "ClaimExtractionResponse",
    "ClaimRoutingResponse",
    "OfferResponse",
    "ConditionPlanResponse",
    "ConditionPacket",
    "ComparisonResolution",
    "SafetyResponse",
)


class DiagnosisFailure(ValueError):
    def __init__(self, code):
        super().__init__("Die lokale Jobdiagnose konnte nicht abgeschlossen werden.")
        self.code = code


def read_job(directory, project_id, job_id):
    """No ProjectStore constructor, migration, journal checkpoint or document read."""
    if str(UUID(project_id)) != project_id or not _JOB_ID.fullmatch(job_id):
        raise DiagnosisFailure("invalid_job_identity")
    database = (Path(directory) / "projects.sqlite3").resolve()
    with closing(
        sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)
    ) as connection:
        connection.execute("PRAGMA query_only=ON")
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        row = None
        if "evidence_jobs" in tables:
            row = connection.execute(
                "SELECT payload FROM evidence_jobs WHERE project_id=? AND id=? AND length(CAST(payload AS BLOB))<=?",
                (project_id, job_id, MAX_JOB_BYTES),
            ).fetchone()
        if row is None:
            legacy = connection.execute(
                "SELECT payload FROM projects WHERE id=? AND length(CAST(payload AS BLOB))<=?",
                (project_id, MAX_JOB_BYTES),
            ).fetchone()
            if legacy:
                raw = json.loads(legacy[0]).get("analysis", {}).get("jobs", {}).get(job_id)
                row = (json.dumps(raw),) if raw is not None else None
        if row is None:
            raise DiagnosisFailure("job_missing_or_oversized")
    job = evidence_models.EvidenceJob.model_validate_json(row[0])
    if job.id != job_id or job.kind != job_id.split(":", 1)[0]:
        raise DiagnosisFailure("job_identity_mismatch")
    if job.kind not in _KINDS:
        raise DiagnosisFailure("job_kind_not_supported")
    return job


def job_contract(job):
    from .structured_tasks import TASK_VERSION, job_key, prompt_schema

    if job.reasoning_effort not in {
        None,
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    }:
        raise DiagnosisFailure("original_options_invalid")
    if not job.prompt or len(job.prompt.encode("utf-8")) > MAX_JOB_BYTES:
        raise DiagnosisFailure("original_prompt_unavailable")
    body = json.loads(job.prompt)
    if (
        not isinstance(body, dict)
        or body.get("task") != job.kind
        or not isinstance(body.get("source_data"), dict)
    ):
        raise DiagnosisFailure("original_prompt_invalid")
    schema_hash = fingerprint(body.get("output_schema"))
    models = [getattr(evidence_models, name) for name in _RESPONSES]
    from .scoring import PointResponse

    models.append(PointResponse)
    legacy = "task_version" in body
    model = next(
        (
            item
            for item in models
            if (item.model_json_schema() if legacy else prompt_schema(item))
            == body.get("output_schema")
        ),
        None,
    )
    if model is None or job.output_schema_hash != schema_hash:
        raise DiagnosisFailure("schema_version_unavailable")
    if (
        job.prompt_sha256 != fingerprint([SYSTEM, job.prompt])
        or job.system_policy_version != SYSTEM_POLICY_VERSION
    ):
        raise DiagnosisFailure("system_or_prompt_drift")
    if (legacy and job.task_version != body["task_version"]) or job.task_version != prompt_version(
        job.kind
    ):
        raise DiagnosisFailure("task_version_drift")
    if job.source_fingerprint != fingerprint(body["source_data"]):
        raise DiagnosisFailure("source_fingerprint_mismatch")
    options = {"reasoning_effort": job.reasoning_effort, "context_tier": job.context_tier}
    identity = (
        fingerprint([TASK_VERSION, job.model, options, SYSTEM, job.prompt])
        if legacy
        else job_key(
            job.kind, job.model, options, job.prompt, job.budget_strategy, job.output_budget_policy
        )
    )
    if job.fingerprint != identity or job.id != f"{job.kind}:{identity}":
        raise DiagnosisFailure("original_options_or_identity_drift")
    return body, model


def _semantic(result, body, model):
    """Reuse production validators, never reconstruct a pipeline coordinator."""
    from .claim_pipeline import validate_routes
    from .conditions import validate_plan
    from .criterion_mapping import valid_mapping
    from .evidence_pipeline import (
        _source_evidence,
        _validate_condition_packet,
        _validate_source_response,
    )
    from .positive_safety import validate_safety

    data, kind = body["source_data"], body["task"]

    def sources():
        return [
            evidence_models.SourceFragment.model_validate({"text": "", "label": "", **f})
            for f in data["source_fragments"]
        ]

    if kind in {
        "reference",
        "reference_context",
        "claim_extraction",
        "offer",
    } and model.__name__ in {
        "ReferenceResponse",
        "ReferenceContextResponse",
        "ClaimExtractionResponse",
        "OfferResponse",
    }:
        fragments = sources()
        primary = (
            [f for f in fragments if f.id in data["primary_fragment_ids"]]
            if data.get("extraction_scope") == "primary_with_context"
            else None
        )
        if _validate_source_response(result, fragments, primary):
            raise ValueError("Einträge benötigen eine Zitatkorrektur.")
    elif (
        kind in {"document_structuring", "document_structure_boundary"}
        and model is evidence_models.DocumentStructureResponse
    ):
        from .document_structure import validate_structure

        validate_structure(result, data["primary_ids"], [e["id"] for e in data["elements"]])
    elif (kind, model) in {
        ("mapping", evidence_models.CriteriaMappingResponse),
        ("mapping_correction", evidence_models.CriteriaMappingResponse),
        ("citation_correction", evidence_models.CitationCorrectionResponse),
    }:
        if kind == "citation_correction":
            fragments = [
                evidence_models.SourceFragment.model_validate(f) for f in data["source_fragments"]
            ]
            primary = [f for f in fragments if f.id in data["primary_fragment_ids"]]
            requested = {i["id"] for i in data["items"]}
            result.retain(
                requested, lambda row: not _source_evidence(row.evidence, fragments, primary)[1]
            )
        else:
            allowed = {c["id"] for c in data["criteria"]}
            requested = {r["id"] for r in data["requirements"]}
            result.retain(requested, lambda row: valid_mapping(row, allowed))
        if len(result.rows) != len(requested):
            raise ValueError("Gültige Antworten fehlen für angeforderte Zeilen.")
    elif kind == "requirement_conditions" and model is evidence_models.ConditionPlanResponse:
        validate_plan(result, data["requirement"]["text"])
    elif kind == "claim_routing" and model is evidence_models.ClaimRoutingResponse:
        validate_routes(result, data["claims"], data["requirements"])
    elif kind == "criterion_scoring":
        from .scoring import _validate_proposals

        _validate_proposals(result, data)
    elif kind in {"comparison", "positive_safety", "comparison_resolution"}:
        fragments = sources()
        if kind == "comparison" and model is evidence_models.ConditionPacket:
            _validate_condition_packet(result, fragments, data["requirement"])
        elif kind == "positive_safety" and model is evidence_models.SafetyResponse:
            validate_safety(result, fragments)
        elif kind == "comparison_resolution" and model is evidence_models.ComparisonResolution:
            from .comparison_resolution import validate_resolution

            validate_resolution(result, data, fragments)
        else:
            return "unavailable"
    else:
        return "unavailable"
    return "passed"


def validate_response(text, job, body, model, usage=None):
    from .budgeting import PROVIDER_OUTPUT_POLICY, output_exceeds_budget
    from .diagnostic_errors import safe_validation_details

    outcome = {"schema_validation": "not_run", "semantic_validation": "not_run", "valid": False}
    usage = usage or {}
    byte_limit, token_limit = body.get("max_output_utf8_bytes"), body.get("max_output_tokens")
    policy = job.output_budget_policy
    if (
        type(token_limit) is not int
        or token_limit <= 0
        or (policy != PROVIDER_OUTPUT_POLICY and (type(byte_limit) is not int or byte_limit <= 0))
    ):
        raise DiagnosisFailure("original_budget_unavailable")
    if output_exceeds_budget(
        text,
        tokens=token_limit,
        byte_limit=byte_limit,
        policy=policy,
        strategy=job.budget_strategy,
        observed=usage.get("response_tokens"),
        incomplete=usage.get("provider_output_incomplete", False),
    ):
        return {**outcome, "failure_stage": "output_budget"}
    try:
        result = model.model_validate_json(json_content(text))
    except ValidationError as error:
        return {
            **outcome,
            "schema_validation": "failed",
            "failure_stage": "schema",
            "validation": safe_validation_details(error, model),
        }
    outcome["schema_validation"] = "passed"
    if not result.complete:
        return {**outcome, "failure_stage": "completeness"}
    try:
        outcome["semantic_validation"] = _semantic(result, body, model)
    except (ValueError, KeyError, TypeError) as error:
        return {
            **outcome,
            "semantic_validation": "failed",
            "failure_stage": "semantic",
            "validation": safe_validation_details(error, model),
        }
    outcome["valid"] = outcome["semantic_validation"] == "passed"
    return outcome


async def _replay(directory, project_id, job, body, model):
    from .copilot_adapter import new_client, start_client, stop_client
    from .copilot_models import available_models, task_timeout, validate_options
    from .structured_tasks import isolated_json_call

    client = None
    report = {"status": "failed", "application_calls": 0}
    execution_seconds = STARTUP_SECONDS + task_timeout(job.reasoning_effort, task=job.kind) + 10
    with (
        tempfile.TemporaryDirectory(prefix="MAE-Job-Diagnosis-") as scratch,
        _trace_environment(execution_seconds + CLEANUP_SECONDS),
    ):
        with diagnostics.diagnostic_run(
            Path(scratch),
            project_id,
            str(uuid4()),
            model="saved_model",
            reasoning_effort=job.reasoning_effort,
            context_tier=job.context_tier,
            text_concurrency=1,
            stage="job_diagnosis",
        ):

            async def work():
                nonlocal client
                options = {
                    "reasoning_effort": job.reasoning_effort,
                    "context_tier": job.context_tier,
                }

                async def startup():
                    nonlocal client
                    client = new_client()
                    await start_client(client)
                    models = await available_models(client)
                    if job.model not in models:
                        raise DiagnosisFailure("original_model_unavailable")
                    validate_options(models[job.model], options)

                await _deadline(startup(), STARTUP_SECONDS, "job_replay_startup")
                usage = {}
                with diagnostics.job_scope(
                    job.id,
                    str(uuid4()),
                    kind=job.kind,
                    model=job.model,
                    job_attempt=1,
                    retry_attempt=1,
                ):
                    diagnostics.record("job.lifecycle", disposition="new", prior_attempts=0)
                    report["application_calls"] = 1
                    try:
                        text = await isolated_json_call(
                            client,
                            job.model,
                            job.kind,
                            body["source_data"],
                            job.prompt,
                            body["output_schema"],
                            usage=usage,
                            **options,
                        )
                        result = validate_response(text, job, body, model, usage)
                        report["validation"] = result
                        if result.get("failure_stage"):
                            captured_job = job.model_copy(
                                update={
                                    key: usage.get(key)
                                    for key in ("response_tokens", "provider_output_incomplete")
                                }
                            )
                            report["capture"] = await capture_invalid_response(
                                directory,
                                project_id,
                                captured_job,
                                text,
                                failure_stage=result["failure_stage"],
                            )
                    except (Exception, asyncio.CancelledError) as error:
                        diagnostics.record(
                            "job.error",
                            error=error,
                            **(
                                diagnostics.cancellation_metadata()
                                if isinstance(error, asyncio.CancelledError)
                                else {}
                            ),
                        )
                        raise
                    if not result["valid"]:
                        diagnostics.record(
                            "run.error", error=DiagnosisFailure("response_validation_failed")
                        )
                    diagnostics.record("job.completed" if result["valid"] else "job.error")
                    report["status"] = (
                        "completed"
                        if result["valid"]
                        else "validation_failed"
                        if result.get("failure_stage")
                        else "validation_incomplete"
                    )

            try:
                await _deadline(work(), execution_seconds, "job_replay")
            except (Exception, asyncio.CancelledError) as error:
                report["issue"] = (
                    error.code if isinstance(error, DiagnosisFailure) else "provider_replay_failed"
                )
                diagnostics.record("run.error", error=error)
            finally:
                if client is not None:
                    try:
                        await _deadline(
                            stop_client(client), CLEANUP_SECONDS, "job_replay_cleanup", cleanup=True
                        )
                    except (Exception, asyncio.CancelledError) as error:
                        report.update(status="failed", issue="replay_cleanup_incomplete")
                        diagnostics.record("cleanup.error", error=error)
                diagnostics.record(
                    "run.result",
                    status="completed" if report["status"] == "completed" else "failed",
                )
        await diagnostics.flush_diagnostics(5)
        report["diagnostics"] = diagnostics.export_diagnostics(Path(scratch), project_id)
    return report


def run_job_diagnosis(profile, output, action, project_id, job_id, capture_id=None):
    """The offline actions do not load credentials, a ProjectStore or an SDK client."""
    profile, output = Path(profile).resolve(), Path(output).resolve()
    # A support output may not overwrite a primary checkpoint, credential or capture.
    if output == profile or output.is_relative_to(profile):
        raise ValueError("Die Ergebnisdatei muss außerhalb des MAE-Profilordners liegen.")
    report = {
        "mode": action,
        "status": "failed",
        "checkpoint_writes": False,
        "document_files_read": False,
        "response_content_exported": False,
        "application_build": application_build_identity(),
    }
    lock = None
    try:
        if action not in {"inspect", "validate", "replay"}:
            raise DiagnosisFailure("unknown_action")
        if action == "replay":
            from .desktop_runtime import InstanceLock

            lock = InstanceLock(profile)
            if not lock.acquire():
                lock = None
                raise DiagnosisFailure("desktop_profile_already_in_use")
        directory = profile / "data"
        job = read_job(directory, project_id, job_id)
        report["job"] = {
            "project_id": project_id,
            "job_id": job.id,
            "kind": job.kind,
            "checkpoint_status": job.status,
            "original_attempts": job.attempts,
        }
        body, model = job_contract(job)
        report["contract"] = {"schema": model.__name__, "original_prompt_verified": True}
        if action == "inspect":
            report["status"] = "completed"
        elif action == "validate":
            if not capture_id:
                raise DiagnosisFailure("capture_id_required")
            capture = load_capture(directory, capture_id, project_id, job)
            report["validation"] = validate_response(
                capture["response"], job, body, model, capture.get("usage")
            )
            report["status"] = (
                "completed"
                if report["validation"]["valid"]
                else "validation_failed"
                if report["validation"].get("failure_stage")
                else "validation_incomplete"
            )
        else:
            if job.status != "failed":
                raise DiagnosisFailure("replay_requires_failed_job")
            from .desktop import prepare

            prepare(profile)
            report.update(asyncio.run(_replay(directory, project_id, job, body, model)))
    except (Exception, KeyboardInterrupt) as error:
        report["issue"] = (
            error.code
            if isinstance(error, (DiagnosisFailure, CaptureUnavailable))
            else "job_diagnosis_unavailable"
        )
    finally:
        if lock is not None:
            lock.close()
    _save_result(output, report)
    return 0 if report["status"] == "completed" else 2
