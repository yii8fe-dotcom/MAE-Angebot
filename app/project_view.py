"""Compact polling view; full journals remain available in JSON and prompt exports."""

from collections import Counter

from app.application.analysis.processing_issues import open_issues


def comparison_diagnostics(project):
    """No source text: raw prompts/responses belong to the explicit project JSON export."""
    if project.run.analysis_mode != "catalogue_batched":
        return None
    job_fields = {
        "id",
        "kind",
        "status",
        "session_id",
        "session_call_index",
        "history_fingerprint",
        "requirement_ids",
        "is_correction",
        "model",
        "reasoning_effort",
        "context_tier",
        "reported_model",
        "reported_reasoning_effort",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "response_tokens",
        "input_tokens_bound",
        "output_tokens_bound",
        "input_utf8_bytes",
        "output_utf8_bytes",
        "effective_input_limit",
        "effective_output_limit",
        "budget_strategy",
        "runtime_seconds",
        "context_lost",
        "provider_output_incomplete",
        "response_failure_reason",
        "fingerprint",
        "source_fingerprint",
        "prompt_sha256",
        "output_schema_hash",
        "task_version",
    }
    plan = project.analysis.comparison_plan
    return {
        "mode": project.run.analysis_mode,
        "policy": project.run.comparison_policy,
        "batch_size": project.run.comparison_batch_size,
        "session_requirement_limit": project.run.comparison_session_limit,
        "budgets": project.run.model_dump(
            include={
                "requested_input_tokens",
                "requested_output_tokens",
                "job_input_tokens",
                "output_tokens",
                "provider_input_tokens",
                "provider_output_tokens",
                "context_tokens",
                "context_reserve_tokens",
                "limits_source",
                "budget_strategy",
            }
        ),
        "progress": comparison_progress(project),
        "packets": [p.model_dump(exclude={"topic"}) for p in plan.packets] if plan else [],
        "plan_fingerprint": plan.fingerprint if plan else None,
        "sessions": [s.model_dump() for s in tuple(project.analysis.comparison_sessions.values())],
        "calls": [
            j.model_dump(include=job_fields)
            for j in tuple(project.analysis.jobs.values())
            if j.session_id
        ],
        "cache_scope": "Provider telemetry only; cross-session cache reuse is not assumed.",
        "raw_context_export": "MAE-Projekt.json: session job_ids resolve ordered prompts and response_text.",
    }


def comparison_progress(project):
    # Sync handlers read in a worker thread while the run inserts journal entries on
    # the event loop. tuple(dict.values()) copies atomically; Python-level iteration
    # over the live dict can fail with "dictionary changed size during iteration".
    analysis = project.analysis
    current = [
        s for s in tuple(analysis.comparison_sessions.values()) if s.run_id == project.run.id
    ]
    call_ids = {i for s in current for i in s.job_ids}
    calls = [j for j in tuple(analysis.jobs.values()) if j.id in call_ids]
    valid = {(r.supplier_id, r.requirement_id) for r in project.results}
    issues = open_issues(project, "comparison")
    opened = {
        (i.supplier_id, i.requirement_id) for i in issues if i.supplier_id and i.requirement_id
    }
    opened.update(
        (i.supplier_id, r.id)
        for i in issues
        if i.supplier_id and i.unit_key == "supplier:" + i.supplier_id
        for r in project.requirements
    )
    opened -= valid
    processed = valid | opened
    packets = analysis.comparison_plan.packets if analysis.comparison_plan else []
    known_cache = [j for j in calls if j.cache_read_tokens is not None]
    return {
        "requirements_total": len(project.requirements) * len(project.suppliers),
        "requirements_processed": len(processed),
        "valid_results": len(valid),
        "open_pairs": len(opened),
        "packets_planned": len(packets) * len(project.suppliers),
        "packets_processed": sum(
            all((s.id, i) in processed for i in p.requirement_ids)
            for s in project.suppliers
            for p in packets
        ),
        "sessions_this_run": len(current),
        "calls_this_run": len(calls),
        "corrections_this_run": sum(j.is_correction for j in calls),
        "cache_reported_calls": len(known_cache),
        "cache_unknown_calls": len(calls) - len(known_cache),
        "cache_read_tokens": sum(j.cache_read_tokens for j in known_cache) if known_cache else None,
        "input_tokens": sum(j.input_tokens for j in calls if j.input_tokens is not None)
        if any(j.input_tokens is not None for j in calls)
        else None,
        "output_tokens": sum(j.output_tokens for j in calls if j.output_tokens is not None)
        if any(j.output_tokens is not None for j in calls)
        else None,
    }


def progress_view(project):
    return {
        "stamp": f"{project.id}:{project.revision}:{project.run.id}:{project.run.updated_at}",
        "status": project.run.status,
    }


def project_view(project, summary=False):
    if project is None or not summary:
        return project
    analysis = project.analysis
    jobs = tuple(analysis.jobs.values())
    coverage = tuple(analysis.coverage.values())
    result = project.model_dump(
        exclude={
            "analysis": {
                "jobs",
                "coverage",
                "claims",
                "requirements",
                "extracted_requirements",
                "requirement_duplicates",
                "requirement_id_map",
                "candidate_graph",
                "global_reference_fragment_ids",
                "mappings",
                "claim_routes",
                "condition_plans",
                "requirement_context_ids",
                "uncertain_offer_fragment_ids",
                "comparison_sessions",
                "comparison_receipts",
            }
        }
    )
    result["analysis"].update(
        jobs={},
        coverage={},
        claims=[],
        requirements=[],
        candidate_graph={},
        global_reference_fragment_ids=[],
        job_counts=dict(Counter(job.status for job in jobs)),
        coverage_counts=dict(Counter(record.phase for record in coverage)),
        coverage_completed_counts=dict(
            Counter(record.phase for record in coverage if record.complete)
        ),
        covered_sections=len(
            {(record.document_id, record.section_id) for record in coverage if record.complete}
        ),
        processing_issue_counts=dict(
            Counter(i.status for i in tuple(analysis.processing_issues.values()))
        ),
        effective_job_output_limits=sorted(
            {j.effective_output_limit for j in jobs if j.effective_output_limit is not None}
        ),
        stages={
            key: stage.model_dump(exclude={"jobs"}) for key, stage in tuple(analysis.stages.items())
        },
        comparison_progress=comparison_progress(project),
    )
    return result
