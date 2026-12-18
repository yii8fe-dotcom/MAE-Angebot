import asyncio
from types import SimpleNamespace
from uuid import uuid4

from app.application.analysis.pipeline.document_structure import plan_ignores_page_blocks
from app.application.analysis.pipeline.evidence_pipeline import (
    EVIDENCE_VERSION,
    run_evidence_pipeline,
)
from app.application.analysis.pipeline.reference_pass import explicit_catalogue
from app.application.analysis.prompts.prompt_registry import prompt_version
from app.application.analysis.tasks.live_activity import attach_client, live_run
from app.application.analysis.tasks.task_failures import ProviderTaskError
from app.application.evaluation.scoring import propose_scores
from app.application.ingestion.preprocessing import prepare_documents
from app.application.ports import document_reader, model_provider
from app.application.token_meter import measured_run, usage_scope
from app.application.workflow.demo import demo_assessment
from app.domain.assessment_validation import validate_assessment
from app.domain.model_policy import resolve_budgets, role_choice, session_options
from app.domain.models import Project, Result, StartRequest, now
from app.domain.processing_issues import completion_retry, open_issues
from app.infrastructure.diagnostics.diagnostics import (
    cancellation_metadata,
    diagnostic_run,
    link_failure,
    mark_cancellation,
    operation,
    preserve_failure,
    record,
)
from app.infrastructure.work_pool import PauseRequested


def settings_change(project: Project, request: StartRequest) -> SimpleNamespace:
    """Which stored work a start with these settings would discard. No side effects."""
    reader = request.reader_model or request.model
    evaluation_options = session_options(request)
    reader_options = session_options(request, reader=bool(request.reader_model))
    reader_changed = bool(project.run.model) and (
        (project.run.reader_model or project.run.model) != reader
        or session_options(project.run, reader=True) != reader_options
    )
    pipeline_changed = bool(project.analysis.fingerprint) and (
        project.analysis.version != EVIDENCE_VERSION
        or any(
            plan_ignores_page_blocks(document, plan)
            for document in project.documents
            if document.active and (plan := project.analysis.document_plans.get(document.id))
        )
    )
    comparison_changed = bool(project.run.model) and (
        project.run.model != request.model
        or session_options(project.run) != evaluation_options
        or project.run.analysis_mode != request.analysis_mode
    )
    mapping_changed = bool(project.run.model) and (
        project.run.mapping_model != request.mapping_model
        or project.run.mapping_reasoning_effort != request.mapping_reasoning_effort
        or project.run.mapping_context_tier != request.mapping_context_tier
    )
    # Only the points depend on this model: findings, and points a person fixed, stay.
    scoring_changed = bool(project.run.model) and (
        role_choice(project.run, "scoring") != role_choice(request, "scoring")
    )
    kept = project.results
    if comparison_changed:
        kept = kept_after_reset(project) if request.analysis_mode == "catalogue_batched" else []
    elif pipeline_changed:
        kept = kept_after_reset(project)
    if request.analysis_mode == "catalogue_batched":
        # Machine results of an earlier comparison instruction are assessed again.
        current = {
            "",
            None,
            prompt_version("comparison_batch"),
            prompt_version("comparison_part_resolution"),
        }
        kept = [r for r in kept if r.reviewed_at or r.prompt_version in current]
    reread = [
        d
        for d in project.documents
        if d.active
        and d.reader == "copilot_vision"
        and (reader_changed or (d.reader_model is not None and d.reader_model != reader))
    ]
    return SimpleNamespace(
        reader=reader,
        evaluation_options=evaluation_options,
        reader_options=reader_options,
        reader_changed=reader_changed,
        comparison_changed=comparison_changed,
        mapping_changed=mapping_changed,
        scoring_changed=scoring_changed,
        pipeline_changed=pipeline_changed,
        kept=kept,
        reimports=word_reimports(project, pipeline_changed),
        reread=reread,
    )


def word_reimports(project: Project, pipeline_changed: bool):
    from app.domain.word_blocks import WORD_IMPORT_VERSION

    return [
        document
        for document in project.documents
        if document.active
        and document.name.lower().endswith(".docx")
        and (document.importer_version != WORD_IMPORT_VERSION or pipeline_changed)
    ]


def kept_after_reset(project: Project) -> list:
    """Results that survive a pipeline reset: person-reviewed with unchanged sources."""
    from app.application.analysis.pipeline.catalogue_comparison import current_human_review

    return [result for result in project.results if current_human_review(project, result)]


def start_impact(project: Project, request: StartRequest) -> dict:
    """Preview for the start dialog: what is kept and what will be assessed again."""
    total_pairs = len(project.requirements) * len(project.suppliers)
    if request.mode != "copilot":
        kept = len(project.results)
        return {
            "settings_changed": False,
            "scoring_changed": False,
            "results_total": kept,
            "results_kept": kept,
            "results_reset": 0,
            "pending_pairs": max(0, total_pairs - kept),
            "pages_to_read": 0,
            "documents_to_read": 0,
            "word_reimports": 0,
            "scores_outdated": list(project.analysis.scores_outdated),
        }
    change = settings_change(project, request)
    rereads = [
        d
        for d in project.documents
        if d.active and d.reader == "copilot_vision" and (not d.read_complete or d in change.reread)
    ]
    kept = len(change.kept)
    return {
        "settings_changed": change.comparison_changed,
        "scoring_changed": change.scoring_changed and bool(project.matrix),
        "results_total": len(project.results),
        "results_kept": kept,
        "results_reset": len(project.results) - kept,
        "pending_pairs": max(0, total_pairs - kept),
        "pages_to_read": sum(d.page_count or 0 for d in rereads),
        "documents_to_read": len(rereads),
        "word_reimports": len(change.reimports),
        "scores_outdated": list(project.analysis.scores_outdated),
    }


class Engine:
    def __init__(self, store, demo_delay=0.32):
        self.store = store
        self.demo_delay = demo_delay
        self.tasks: dict[str, asyncio.Task] = {}

    def start(self, project: Project, request: StartRequest):
        with self.store.lock:
            current = self.store.projects.get(project.id)
            if current is not None and current is not project:
                raise ValueError("Der Vergleich wurde inzwischen geändert. Bitte neu laden.")
            self._start(project, request)

    async def settle(self, timeout=15):
        """Wait for runs that are no longer active but still close their SDK client.

        A pause publishes the paused state before the provider connection is
        closed. A resume in that window must neither fail as "already running"
        nor start a second client next to the closing one.
        """
        closing = set()
        for identifier, task in tuple(self.tasks.items()):
            current = self.store.projects.get(identifier)
            if not task.done() and (current is None or current.run.status != "running"):
                closing.add(task)
        if not closing:
            return
        _, pending = await asyncio.wait(closing, timeout=timeout)
        if pending:
            raise ValueError("Die vorherige Analyse wird noch beendet. Bitte kurz warten.")

    def _start(self, project: Project, request: StartRequest):
        if any(not task.done() for task in self.tasks.values()):
            raise ValueError(
                "Eine Analyse läuft bereits. Bitte diese zuerst pausieren oder beenden."
            )
        if request.mode == "demo" and not project.is_demo:
            raise ValueError(
                "Die Demo kann nur die mitgelieferten Beispieldaten auswerten. Für eigene Dateien bitte GitHub Copilot verbinden."
            )
        if request.mode == "copilot" and (not request.consent or not request.model):
            raise ValueError(
                "Bitte ein freigegebenes Modell auswählen und die Übertragung der Seitenbilder und Dokumenttexte an GitHub Copilot bestätigen."
            )
        if request.mode == "demo" and len(project.results) == len(project.requirements) * len(
            project.suppliers
        ):
            raise ValueError("Dieser Vergleich ist bereits vollständig analysiert.")
        if (
            not any(d.active and d.kind == "reference" for d in project.documents)
            or not project.suppliers
        ):
            raise ValueError(
                "Für die Analyse sind ein Referenzlastenheft und mindestens ein Lieferant erforderlich."
            )
        # The live project is prepared in place (running tasks and callers share it).
        # Keep the prior state so a failed checkpoint never leaves a phantom run.
        before = project.model_copy(deep=True)
        archive_reason = None
        if request.mode == "copilot":
            reparsed = {}
            change = settings_change(project, request)
            for document in change.reimports:
                data = document_reader().original_word_bytes(document, self.store.directory)
                fresh = document_reader().read_document(document.name, data, document.kind)
                fresh.id = document.id
                fresh.original_path = document.original_path
                fresh.revision = document.revision
                fresh.replaces_document_id = document.replaces_document_id
                reparsed[document.id] = fresh
            reader = change.reader
            evaluation_options = change.evaluation_options
            reader_options = change.reader_options
            reset = change.comparison_changed or change.pipeline_changed
            rejudge = reset or change.mapping_changed or change.reader_changed or bool(reparsed)
            if rejudge or change.scoring_changed:
                reason = (
                    "Word-Importer geändert; Originale neu eingelesen"
                    if reparsed
                    else "Modell, Effort, Kontext, Prüfumfang oder Pipelineversion geändert"
                )
                # Archived together with the new state in one transaction below.
                archive_reason = reason
                project.revision += 1
                project.history.append(
                    {
                        "revision": project.revision,
                        "reason": reason,
                        "created_at": now(),
                    }
                )
                if reset:
                    if change.pipeline_changed:
                        project.analysis.version = EVIDENCE_VERSION
                    project.analysis.document_plans = {}
                    project.analysis.stages = {}
                    project.analysis.processing_issues = {}
                    project.analysis.requirement_context_ids = {}
                    project.analysis.comparison_plan = None
                    project.analysis.comparison_receipts = {}
                    project.analysis.comparison_sessions = {}
                    project.analysis.offer_partitions.clear()
                    project.analysis.criterion_part_evidence.clear()
                    project.analysis.criterion_evidence.clear()
                    if request.analysis_mode == "catalogue_batched":
                        # The archived revision keeps the old pipeline's evidence.
                        # Its claim index must not appear as work of the new mode.
                        project.analysis.claims = []
                        project.analysis.claim_routes = []
                        project.analysis.candidate_graph = {}
                        project.analysis.uncertain_offer_fragment_ids = []
                        project.analysis.condition_plans = {}
                        project.analysis.coverage = {}
                        project.analysis.planned_comparison_packets = 0
                    project.analysis.reference_complete = project.analysis.offers_complete = False
                if project.matrix and rejudge:
                    project.matrix.revision += 1
                    project.matrix.history.append(
                        {
                            "revision": project.matrix.revision,
                            "reason": "Modelleinstellungen oder Prüfumfang geändert",
                        }
                    )
                    for score in project.matrix.scores:
                        score.confirmed = score.manual = False
            # The preview counts exactly these results; the comparison would drop the rest.
            project.results = change.kept
            for document in change.reread:
                document.sections = []
                document.read_complete = False
                document.reader_model = None
            if change.reread:
                project.analysis.reference_complete = project.analysis.offers_complete = False
            if reparsed:
                project.documents = [reparsed.get(d.id, d) for d in project.documents]
                project.analysis.reference_complete = project.analysis.offers_complete = False
            if not project.matrix and not project.catalog_requirements:
                # Extracted requirements of an earlier run are not a user catalogue.
                project.catalog_requirements = [
                    r.model_copy(deep=True) for r in explicit_catalogue(project)
                ]
            project.run.reader_model = reader
            project.run.reader_uses_evaluation_settings = not bool(request.reader_model)
            project.run.reasoning_effort = evaluation_options["reasoning_effort"]
            project.run.context_tier = evaluation_options["context_tier"]
            project.run.reader_reasoning_effort = reader_options["reasoning_effort"]
            project.run.reader_context_tier = reader_options["context_tier"]
            project.run.requested_input_tokens = request.job_input_tokens
            project.run.requested_output_tokens = request.output_tokens
            project.run.context_reserve_tokens = 8192
            project.run.job_input_tokens = project.run.output_tokens = None
            project.run.input_token_factor = 1.0
            project.run.context_tokens = 0
            project.run.provider_input_tokens = project.run.provider_output_tokens = None
            project.run.mapping_output_tokens = None
            project.run.mapping_context_tokens = project.run.mapping_input_tokens = 0
            project.run.limits_source = "pending-model-discovery"
            project.run.analysis_mode = request.analysis_mode
            project.run.comparison_policy = request.comparison_policy
            project.run.comparison_batch_size = request.comparison_batch_size
            project.run.comparison_session_limit = request.comparison_session_limit
            project.run.mapping_model = request.mapping_model
            project.run.mapping_reasoning_effort = request.mapping_reasoning_effort
            project.run.mapping_context_tier = request.mapping_context_tier
            project.run.scoring_context_tokens = project.run.scoring_input_tokens = 0
            project.run.scoring_output_tokens = project.run.scoring_provider_input_tokens = None
            project.run.scoring_model = request.scoring_model
            project.run.scoring_reasoning_effort = request.scoring_reasoning_effort
            project.run.scoring_context_tier = request.scoring_context_tier
            project.run.text_concurrency = request.text_concurrency
            project.run.budget_strategy = request.budget_strategy
            project.run.id = str(uuid4())
        project.run.status = "running"
        project.run.stage = (
            "reading"
            if any(d.active and not d.read_complete for d in project.documents)
            else "document_structuring"
        )
        project.run.mode = request.mode
        project.run.model = request.model if request.mode == "copilot" else "demo-fixture-v1"
        project.run.error = None
        project.run.pause_requested = False
        project.run.started_at = project.run.started_at or now()
        try:
            if archive_reason:
                self.store.save(project, archive=before, reason=archive_reason)
            else:
                self.store.save(project)
        except BaseException:
            # Nothing was published: restore the unchanged project in place.
            for name in type(project).model_fields:
                setattr(project, name, getattr(before, name))
            raise
        self.tasks[project.id] = asyncio.create_task(self._run(project))

    async def _run(self, project):
        if project.run.mode != "copilot":
            return await self._run_impl(project)
        with (
            live_run(project),
            usage_scope(project.id, project.run.id),
            measured_run(project),
            diagnostic_run(
                self.store.directory,
                project.id,
                project.run.id,
                model=project.run.model,
                reasoning_effort=project.run.reasoning_effort,
                context_tier=project.run.context_tier,
                text_concurrency=project.run.text_concurrency,
            ),
        ):
            try:
                await self._run_impl(project)
            finally:
                record("run.result", status=project.run.status, stage=project.run.stage)

    async def _run_impl(self, project):
        client = None
        pending_error = None
        try:
            if project.run.mode == "copilot":
                with operation("client.initialize"):
                    client = model_provider().new_client()
                attach_client(client)
                try:
                    with operation("client.start", timeout_seconds=45):
                        await asyncio.wait_for(model_provider().start_client(client), 45)
                    with operation("models.list", timeout_seconds=30):
                        allowed = await asyncio.wait_for(
                            model_provider().available_models(client), 30
                        )
                except Exception as error:  # noqa: BLE001 — sanitize external SDK failures at the boundary
                    raise link_failure(
                        ProviderTaskError(model_provider().friendly_error(error)), error
                    ) from None
                if project.run.model not in allowed:
                    raise ValueError(
                        "Das ausgewählte Modell ist für diesen Copilot-Zugang nicht freigegeben."
                    )
                needs_vision = any(
                    d.active
                    and (
                        (d.reader == "copilot_vision" and not d.read_complete)
                        or any(i.status != "unsupported" for i in d.images)
                    )
                    for d in project.documents
                )
                reader_model = project.run.reader_model or project.run.model
                if needs_vision and (
                    reader_model not in allowed
                    or not getattr(
                        getattr(allowed[reader_model].capabilities, "supports", None),
                        "vision",
                        False,
                    )
                ):
                    raise ValueError(
                        "Für das visuelle Lesen der Dokumentbilder bitte ein Copilot-Modell mit Bildverständnis auswählen."
                    )
                model_provider().validate_options(
                    allowed[project.run.model], session_options(project.run)
                )
                if needs_vision:
                    model_provider().validate_options(
                        allowed[reader_model], session_options(project.run, reader=True)
                    )
                limits = model_provider().model_limits(
                    allowed[project.run.model], project.run.context_tier
                )
                for key, value in resolve_budgets(
                    limits,
                    project.run.requested_input_tokens,
                    project.run.requested_output_tokens,
                    strategy=project.run.budget_strategy,
                ).items():
                    setattr(project.run, key, value)
                record(
                    "budgets.resolved",
                    requested_input_tokens=project.run.requested_input_tokens,
                    requested_output_tokens=project.run.requested_output_tokens,
                    output_budget_mode="provider-maximum"
                    if project.run.requested_output_tokens is None
                    else "explicit",
                    effective_input_tokens=project.run.job_input_tokens,
                    effective_output_tokens=project.run.output_tokens,
                    context_tokens=project.run.context_tokens,
                    context_reserve_tokens=project.run.context_reserve_tokens,
                    provider_input_tokens=project.run.provider_input_tokens,
                    provider_output_tokens=project.run.provider_output_tokens,
                )
                for role, label in (
                    ("mapping", "Das Zuordnungsmodell"),
                    ("scoring", "Das Modell für die Punktevergabe"),
                ):
                    if not getattr(project.run, role + "_model"):
                        continue
                    name, options = role_choice(project.run, role)
                    own_model = allowed.get(name)
                    if own_model is None:
                        raise ValueError(
                            label + " ist für diesen Copilot-Zugang nicht freigegeben."
                        )
                    model_provider().validate_options(own_model, options)
                    budget = resolve_budgets(
                        model_provider().model_limits(own_model, options["context_tier"]),
                        project.run.requested_input_tokens,
                        project.run.requested_output_tokens,
                        strategy=project.run.budget_strategy,
                    )
                    setattr(project.run, role + "_context_tokens", budget["context_tokens"])
                    setattr(project.run, role + "_input_tokens", budget["job_input_tokens"])
                    setattr(project.run, role + "_output_tokens", budget["output_tokens"])
                    if role == "scoring":
                        project.run.scoring_provider_input_tokens = budget["provider_input_tokens"]
                self.store.save(project)

                async def process():
                    finished = (
                        await prepare_documents(project, client, self.store)
                        and await run_evidence_pipeline(project, client, self.store)
                        and await propose_scores(project, client, self.store)
                    )
                    if project.run.pause_requested:
                        raise PauseRequested()
                    return finished

                if not await process():
                    return
                remaining = open_issues(project)
                if any(issue.retryable for issue in remaining):
                    with completion_retry(remaining):
                        if not await process():
                            return
                    remaining = open_issues(project)
                project.run.status = "completed_with_warnings" if remaining else "completed"
                return
            done = {(r.requirement_id, r.supplier_id) for r in project.results}
            for req_index, requirement in enumerate(project.requirements):
                for supplier_index, supplier in enumerate(project.suppliers):
                    if (requirement.id, supplier.id) in done:
                        continue
                    if project.run.pause_requested:
                        project.run.status = "paused"
                        return
                    project.run.current_requirement = requirement.id
                    project.run.current_supplier = supplier.id
                    self.store.save(project)
                    await asyncio.sleep(self.demo_delay)
                    assessment = demo_assessment(project, req_index, supplier_index)
                    validate_assessment(assessment, project, supplier.id)
                    result = Result(
                        **assessment.model_dump(),
                        requirement_id=requirement.id,
                        supplier_id=supplier.id,
                        mode=project.run.mode,
                        model=project.run.model,
                    )
                    project.results.append(result)
                    try:
                        self.store.save(project)
                    except Exception:
                        project.results.pop()
                        raise
                    done.add((requirement.id, supplier.id))
            project.run.status = "completed"
        except PauseRequested:
            project.run.status = "paused"
        except asyncio.CancelledError as exc:
            pending_error = exc
            record("run.cancelled", error=exc, stage=project.run.stage, **cancellation_metadata())
            project.run.status = "cancelled"
        except ValueError as exc:
            pending_error = exc
            record("run.error", error=exc, stage=project.run.stage)
            project.run.status = "failed"
            project.run.error = str(exc)
        except Exception as exc:  # noqa: BLE001 — persist failures from the external SDK task
            pending_error = exc
            record("run.error", error=exc, stage=project.run.stage)
            project.run.status = "failed"
            project.run.error = model_provider().friendly_error(exc)
        finally:
            if client:
                with operation("client.cleanup"), preserve_failure(pending_error):
                    await model_provider().stop_client(client)
            # A paused run can be reviewed while its SDK connection is closing.
            # The finished task must never overwrite that newer project object.
            with self.store.lock:
                if self.store.get(project.id) is project:
                    project.run.current_requirement = None
                    project.run.current_supplier = None
                    project.run.current_document = None
                    project.run.current_page = None
                    project.run.pause_requested = False
                    self.store.save(project)

    async def control(self, project, action):
        if project.run.status != "running":
            raise ValueError("Diese Analyse läuft gerade nicht.")
        if action == "pause":
            project.run.pause_requested = True
            self.store.save(project)
        else:
            task = self.tasks.get(project.id)
            if task and not task.done():
                mark_cancellation(task, "user")
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    # Cancellation before the task's first instruction never reaches its finally.
                    project.run.status = "cancelled"
                    project.run.pause_requested = False
                    self.store.save(project)

    async def shutdown(self):
        active = [task for task in self.tasks.values() if not task.done()]
        for task in active:
            mark_cancellation(task, "shutdown")
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
