"""Versioned evidence checkpoints; independent of the project models to avoid cycles."""

from collections import Counter
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, OnErrorOmit, field_validator

from .response_validation import RequiredText


class StrictEvidenceModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceCitation(StrictEvidenceModel):
    document_id: str
    section_id: str
    quote: RequiredText

    @field_validator("quote")
    @classmethod
    def nonempty_quote(cls, value):
        if not value.strip():
            raise ValueError("Ein Quellenzitat darf nicht leer sein.")
        return value


class SourceFragment(StrictEvidenceModel):
    id: str
    document_id: str
    section_id: str
    label: str
    kind: str
    text: str
    start: int
    end: int
    provenance: dict[str, Any] = Field(default_factory=dict)


class AtomicRequirementRecord(StrictEvidenceModel):
    id: str = ""
    title: RequiredText
    text: RequiredText
    conditions: str = ""
    priority: Literal["Muss", "Soll", "Kann", "Unklar"] = "Unklar"
    evidence: list[SourceCitation] = Field(min_length=1)
    criterion_ids: list[str] = Field(default_factory=list)
    comparison_uncertainty: str = ""


class ReferenceResponse(StrictEvidenceModel):
    complete: bool
    requirements: list[AtomicRequirementRecord]
    uncertainty: str = ""
    context_scope: Literal["local", "global", "uncertain"] = "uncertain"


class RequirementDuplicateGroup(StrictEvidenceModel):
    keep_id: str
    duplicate_ids: list[str] = Field(min_length=1)
    rationale: RequiredText


class RequirementDeduplicationResponse(StrictEvidenceModel):
    complete: bool
    groups: list[RequirementDuplicateGroup]


class MappingResponse(StrictEvidenceModel):
    complete: bool
    criterion_ids: list[str]
    rationale: str


class CriterionMatch(StrictEvidenceModel):
    criterion_id: str
    rationale: RequiredText


class MappingRow(StrictEvidenceModel):
    id: str
    matches: list[CriterionMatch]
    unmapped_reason: str = ""


class RowResponse(StrictEvidenceModel):
    complete: bool

    @field_validator("rows", mode="before", check_fields=False)
    @classmethod
    def unique_rows(cls, rows):
        if not isinstance(rows, list):
            return rows
        rows = [r.model_dump() if isinstance(r, BaseModel) else r for r in rows]
        identified = [r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)]
        counts = Counter(r["id"] for r in identified)
        return [r for r in identified if counts[r["id"]] == 1]

    def retain(self, requested, valid):
        self.rows = [row for row in self.rows if row.id in requested and valid(row)]


class CriteriaMappingResponse(RowResponse):
    rows: list[OnErrorOmit[MappingRow]]


class CitationRow(StrictEvidenceModel):
    id: str
    evidence: list[SourceCitation]


class CitationCorrectionResponse(RowResponse):
    rows: list[OnErrorOmit[CitationRow]]


class CitationRepairPlan(StrictEvidenceModel):
    # Original positions retain catalogue order when accepted and repaired items are merged.
    drafts: dict[int, dict[str, Any]]
    reasons: dict[int, list[str]]


class MappingRecord(StrictEvidenceModel):
    requirement_id: str
    criterion_id: str | None = None
    rationale: str
    job_id: str
    candidate_fingerprint: str


class ReferenceContextResponse(StrictEvidenceModel):
    complete: bool
    evidence: list[SourceCitation]
    uncertainty: str = ""


class OfferClaim(StrictEvidenceModel):
    text: RequiredText
    evidence: list[SourceCitation] = Field(min_length=1)
    limitation: str = ""
    requirement_ids: list[str] = Field(default_factory=list)
    applicability: Literal["direct", "global", "uncertain", "irrelevant"] = "uncertain"
    id: str = ""
    fragment_ids: list[str] = Field(default_factory=list)
    claim_kind: str = "assertion"
    scope: Literal["local", "global", "uncertain"] = "uncertain"


class ClaimDraft(StrictEvidenceModel):
    text: RequiredText
    evidence: list[SourceCitation] = Field(min_length=1)
    limitation: str = ""
    claim_kind: Literal[
        "assertion", "limitation", "option", "exclusion", "deviation", "cross_reference"
    ] = "assertion"
    scope: Literal["local", "global", "uncertain"] = "uncertain"


class ClaimExtractionResponse(StrictEvidenceModel):
    complete: bool
    claims: list[ClaimDraft]
    uncertainty: str = ""


class ClaimRoute(StrictEvidenceModel):
    claim_id: str
    requirement_ids: list[str]
    rationale: RequiredText
    uncertain: bool = False


class ClaimRoutingResponse(StrictEvidenceModel):
    complete: bool
    routes: list[ClaimRoute]


class ClaimRouteRecord(ClaimRoute):
    job_id: str


class OfferResponse(StrictEvidenceModel):
    complete: bool
    claims: list[OfferClaim]
    uncertainty: str = ""


class PacketAssessment(StrictEvidenceModel):
    complete: bool
    status: Literal["fulfilled", "partial", "not_fulfilled", "not_evidenced", "contradictory"]
    rationale: RequiredText
    evidence: list[SourceCitation]
    clarification: str = ""


class ConditionSpec(StrictEvidenceModel):
    id: str
    text: str
    start: int
    end: int


class ConditionPlanResponse(StrictEvidenceModel):
    complete: bool
    segments: list[str] = Field(min_length=1)


class ConditionResult(PacketAssessment):
    condition_id: str


class ConditionPacket(StrictEvidenceModel):
    complete: bool
    requirement_id: str
    condition_results: list[ConditionResult]


class SafetyConcern(StrictEvidenceModel):
    fragment_id: str
    rationale: RequiredText
    evidence: list[SourceCitation] = Field(min_length=1)


class SafetyResponse(StrictEvidenceModel):
    complete: bool
    reviewed_fragment_ids: list[str]
    concerns: list[SafetyConcern]
    uncertainty: str = ""


class ConcernResolution(StrictEvidenceModel):
    concern_id: str
    resolved: bool
    rationale: RequiredText
    evidence: list[SourceCitation]


class ComparisonResolution(PacketAssessment):
    requirement_id: str
    supplier_id: str
    addressed_packet_ids: list[str]
    concern_resolutions: list[ConcernResolution]


class EvidenceJob(StrictEvidenceModel):
    citation_repair: CitationRepairPlan | None = None
    correction_job_id: str | None = None
    id: str
    kind: str
    status: Literal["running", "completed", "failed", "cancelled"] = "running"
    fingerprint: str
    input_tokens_bound: int = 0
    output_tokens_bound: int = 0
    attempts: int = 0
    result: dict[str, Any] | None = None
    error: str | None = None
    prompt: str = ""
    model: str = ""
    reasoning_effort: str | None = None
    context_tier: Literal["default", "long_context"] = "default"
    requirement_id: str | None = None
    supplier_id: str | None = None
    task_version: str = ""
    system_policy_version: str = ""
    input_schema_hash: str = ""
    output_schema_hash: str = ""
    source_fingerprint: str = ""
    prompt_sha256: str = ""
    budget_strategy: str = "utf8-bound"
    input_utf8_bytes: int = 0
    output_utf8_bytes: int = 0
    runtime_seconds: float = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    reasoning_tokens: int | None = None
    response_tokens: int | None = None
    output_budget_policy: str = "estimated-v1"
    provider_output_incomplete: bool = False
    provider_error_category: str | None = None
    response_failure_reason: (
        Literal[
            "json_invalid",
            "schema_invalid",
            "source_validation",
            "output_incomplete",
            "output_budget",
            "model_incomplete",
            "condition_incomplete",
        ]
        | None
    ) = None
    response_retry_on_resume: bool = False
    validation_feedback: list[dict[str, Any]] = Field(default_factory=list)
    effective_input_limit: int | None = None
    effective_output_limit: int | None = None
    session_id: str | None = None
    session_call_index: int | None = None
    history_fingerprint: str = ""
    requirement_ids: list[str] = Field(default_factory=list)
    is_correction: bool = False
    response_text: str = ""
    cache_write_tokens: int | None = None
    reported_model: str | None = None
    reported_reasoning_effort: str | None = None
    context_lost: bool = False


class DocumentGroup(StrictEvidenceModel):
    topic: RequiredText
    role: Literal["content", "table_of_contents", "metadata", "global_context", "uncertain"]
    primary_ids: list[str] = Field(min_length=1)
    context_ids: list[str] = Field(default_factory=list)
    uncertainty: str = ""


class DocumentStructureResponse(StrictEvidenceModel):
    complete: bool
    groups: list[DocumentGroup] = Field(min_length=1)
    global_context_ids: list[str] = Field(default_factory=list)
    uncertainty: str = ""


class DocumentStructurePlan(StrictEvidenceModel):
    document_id: str
    fingerprint: str
    groups: list[DocumentGroup]
    global_context_ids: list[str] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)
    jobs: list[str] = Field(default_factory=list)
    element_fingerprint: str
    # Virtual IDs only split oversized physical elements; offsets refer to originals.
    spans: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Per-request short model IDs resolve exactly to version-bound source IDs.
    model_id_maps: dict[str, dict[str, str]] = Field(default_factory=dict)


class CoverageRecord(StrictEvidenceModel):
    document_id: str
    section_id: str
    fragment_id: str
    start: int
    end: int
    phase: Literal[
        "structure",
        "reference",
        "context",
        "offer",
        "comparison",
        "safety",
        "comparison_resolution",
    ]
    job_id: str
    requirement_id: str | None = None
    supplier_id: str | None = None
    complete: bool = False


class StageRecord(StrictEvidenceModel):
    fingerprint: str
    dependencies: dict[str, str] = Field(default_factory=dict)
    status: Literal["running", "completed", "partial"] = "running"
    output_fingerprint: str = ""
    completed_at: str | None = None
    runtime_seconds: float = 0
    jobs: dict[str, str] = Field(default_factory=dict)
    issue_ids: list[str] = Field(default_factory=list)


class ProcessingIssue(StrictEvidenceModel):
    id: str
    phase: str
    unit_key: str
    status: Literal["failed", "blocked", "warning", "resolved"] = "failed"
    retryable: bool = False
    input_fingerprint: str | None = None
    document_id: str | None = None
    requirement_id: str | None = None
    supplier_id: str | None = None
    criterion_id: str | None = None
    fragment_ids: list[str] = Field(default_factory=list)
    reason: str
    job_id: str | None = None
    attempts: int = 0
    dependencies: list[str] = Field(default_factory=list)
    validation_feedback: list[dict[str, Any]] = Field(default_factory=list)


class OfferCut(StrictEvidenceModel):
    opening: RequiredText
    occurrence: int = Field(default=1, ge=1)
    topic: RequiredText


class OfferSubdivision(StrictEvidenceModel):
    complete: Literal[True]
    cuts: list[OfferCut] = Field(min_length=1)


class OfferInterval(StrictEvidenceModel):
    element_id: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)


class OfferPart(StrictEvidenceModel):
    block_ids: list[str] = Field(default_factory=list)
    intervals: list[OfferInterval] = Field(default_factory=list)


class OfferPartPlan(StrictEvidenceModel):
    complete: Literal[True]
    parts: list[OfferPart] = Field(min_length=1)
    package_context_ids: list[str] = Field(default_factory=list)


class ComparisonPacket(StrictEvidenceModel):
    id: str
    topic: RequiredText
    requirement_ids: list[str] = Field(min_length=1, max_length=10)


class ComparisonPlan(StrictEvidenceModel):
    fingerprint: str
    packets: list[ComparisonPacket]
    job_id: str | None = None


class ComparisonRow(StrictEvidenceModel):
    requirement_id: str
    complete: bool
    status: (
        Literal["fulfilled", "partial", "not_fulfilled", "not_evidenced", "contradictory"] | None
    )
    rationale: RequiredText
    evidence: list[SourceCitation]
    clarification: str = ""
    requirement_issue: str = ""


class ResolvedPartRow(ComparisonRow):
    supplier_id: str
    addressed_packet_ids: list[str]


class ResolutionBatch(StrictEvidenceModel):
    complete: bool
    results: list[ResolvedPartRow]


class StoredPartRow(StrictEvidenceModel):
    input_fingerprint: str
    row: ComparisonRow
    job_id: str


class SupplierPartition(StrictEvidenceModel):
    source_fingerprint: str
    plan_job_id: str
    trigger_requirement: str | None = None
    part_sources: dict[str, str]
    rows: dict[str, dict[str, StoredPartRow]] = Field(default_factory=dict)


class ComparisonBatchResponse(StrictEvidenceModel):
    results: list[ComparisonRow]


class ComparisonSessionRecord(StrictEvidenceModel):
    id: str
    supplier_id: str
    run_id: str
    fingerprint: str
    sdk_session_id: str | None = None
    status: Literal["active", "closed", "interrupted"] = "active"
    close_reason: str = ""
    requirement_ids: list[str] = Field(default_factory=list)
    job_ids: list[str] = Field(default_factory=list)
    model: str
    reasoning_effort: str | None = None
    context_tier: str = "default"


class ComparisonReceipt(StrictEvidenceModel):
    input_fingerprint: str
    output_fingerprint: str
    job_id: str


class CriterionEvidenceEntry(StrictEvidenceModel):
    criterion_id: str
    fact: RequiredText
    evidence: list[SourceCitation]


class CriterionEvidenceResponse(StrictEvidenceModel):
    entries: list[CriterionEvidenceEntry]


class CriterionEvidenceSheet(CriterionEvidenceResponse):
    input_fingerprint: str
    part_receipts: dict[str, str] = Field(default_factory=dict)
    plan_job_id: str | None = None
    failed_run_id: str | None = None
    warning: str = ""


class EvidenceState(StrictEvidenceModel):
    requirement_context_ids: dict[str, list[str]] = Field(default_factory=dict)
    version: str = "mea-evidence-v2"
    fingerprint: str = ""
    jobs: dict[str, EvidenceJob] = Field(default_factory=dict)
    coverage: dict[str, CoverageRecord] = Field(default_factory=dict)
    requirements: list[AtomicRequirementRecord] = Field(default_factory=list)
    extracted_requirements: list[AtomicRequirementRecord] = Field(default_factory=list)
    requirement_duplicates: list[RequirementDuplicateGroup] = Field(default_factory=list)
    requirement_id_map: dict[str, str] = Field(default_factory=dict)
    claims: list[OfferClaim] = Field(default_factory=list)
    unassigned_requirement_ids: list[str] = Field(default_factory=list)
    reference_complete: bool = False
    offers_complete: bool = False
    review_required: list[str] = Field(default_factory=list)
    # Inputs that changed after the last point assignment (e.g. internal supplier notes);
    # cleared when the scoring stage completes again.
    scores_outdated: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    execution_mode: Literal["targeted", "exhaustive", "catalogue_batched"] = "targeted"
    comparison_plan: ComparisonPlan | None = None
    comparison_sessions: dict[str, ComparisonSessionRecord] = Field(default_factory=dict)
    offer_partitions: dict[str, SupplierPartition] = Field(default_factory=dict)
    comparison_receipts: dict[str, ComparisonReceipt] = Field(default_factory=dict)
    criterion_part_evidence: dict[str, dict[str, CriterionEvidenceSheet]] = Field(
        default_factory=dict
    )
    criterion_evidence: dict[str, CriterionEvidenceSheet] = Field(default_factory=dict)
    planned_comparison_packets: int = 0
    candidate_graph: dict[str, list[str]] = Field(default_factory=dict)
    global_reference_fragment_ids: list[str] = Field(default_factory=list)
    mappings: list[MappingRecord] = Field(default_factory=list)
    claim_routes: list[ClaimRouteRecord] = Field(default_factory=list)
    uncertain_offer_fragment_ids: list[str] = Field(default_factory=list)
    stages: dict[str, StageRecord] = Field(default_factory=dict)
    metrics: dict[str, int | float] = Field(default_factory=dict)
    condition_plans: dict[str, list[ConditionSpec]] = Field(default_factory=dict)
    document_plans: dict[str, DocumentStructurePlan] = Field(default_factory=dict)
    processing_issues: dict[str, ProcessingIssue] = Field(default_factory=dict)
