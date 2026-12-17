from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.evidence_models import ConditionResult, EvidenceState
from app.domain.matrix_models import MatrixConfiguration
from app.infrastructure.budgeting import DEFAULT_BUDGET_STRATEGY, BudgetStrategy
from app.infrastructure.response_validation import RequiredText

Status = Literal["fulfilled", "partial", "not_fulfilled", "not_evidenced", "contradictory"]
RunStatus = Literal[
    "idle", "running", "paused", "completed", "completed_with_warnings", "failed", "cancelled"
]
LABELS = {
    "fulfilled": "Erfüllt",
    "partial": "Teilweise",
    "not_fulfilled": "Nicht erfüllt",
    "not_evidenced": "Nicht belegt",
    "contradictory": "Widersprüchlich",
}


def now() -> str:
    return datetime.now(UTC).isoformat()


class Section(BaseModel):
    id: str
    label: str
    text: str
    page_number: int | None = None
    block_id: str | None = None
    heading_path: list[str] = Field(default_factory=list)
    source_coordinates: list[float] = Field(default_factory=list)
    kind: str = "text"
    blocks: list[dict] = Field(default_factory=list)
    reader_metadata: dict[str, str | int | None] = Field(default_factory=dict)
    reading_attempts: list[dict[str, Any]] = Field(default_factory=list)
    source_part: str = ""
    source_path: str = ""
    parent_id: str | None = None
    related_ids: list[str] = Field(default_factory=list)


class DocumentImage(BaseModel):
    id: str
    section_id: str
    source_part: str
    relationship_id: str = ""
    asset_part: str = ""
    sha256: str = ""
    status: Literal["pending", "completed", "unsupported"] = "pending"
    reason: str = ""
    transcription: str = ""
    description: str = ""
    uncertainties: list[str] = Field(default_factory=list)
    is_blank: bool = False
    fingerprint: str = ""
    metadata: dict = Field(default_factory=dict)


class Document(BaseModel):
    id: str
    name: str
    kind: Literal["catalog", "reference", "offer"]
    sections: list[Section]
    sha256: str
    size: int
    warnings: list[str] = Field(default_factory=list)
    reader: Literal["text", "copilot_vision", "pdf_extractor"] = "text"
    page_count: int = 0
    read_complete: bool = True
    reader_model: str | None = None
    active: bool = True
    revision: int = 1
    replaces_document_id: str | None = None
    original_path: str | None = None
    importer_version: str = ""
    images: list[DocumentImage] = Field(default_factory=list)
    unprocessed_objects: list[dict] = Field(default_factory=list)
    structure_metadata: dict = Field(default_factory=dict)


class Requirement(BaseModel):
    id: str
    title: str
    text: str
    category: str = "Allgemein"
    priority: str = "Muss"
    source: str
    criterion_ids: list[str] = Field(default_factory=list)
    evidence: list["Evidence"] = Field(default_factory=list)
    conditions: str = ""
    original_source: str = ""
    comparison_uncertainty: str = ""


class Supplier(BaseModel):
    id: str
    name: str
    document_id: str
    document_ids: list[str] = Field(default_factory=list)
    # Optional buyer-internal knowledge (e.g. delivery reliability, LEB/LPB results,
    # communication experience). Scoring uses it as evidence; it is never required.
    internal_notes: str = Field(default="", max_length=8000)


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: str
    section_id: str
    quote: RequiredText

    @field_validator("quote")
    @classmethod
    def nonempty_quote(cls, value):
        if not value.strip():
            raise ValueError("Ein Quellenzitat darf nicht leer sein.")
        return value


class Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Status
    rationale: RequiredText
    evidence: list[Evidence]
    clarification: str = ""


class Result(Assessment):
    evidence: list[Evidence]
    rationale: RequiredText
    clarification: str = ""
    requirement_id: str
    supplier_id: str
    mode: Literal["demo", "copilot"]
    model: str
    prompt_version: str = "mea-v1"
    created_at: str = Field(default_factory=now)
    input_fingerprint: str = ""
    review_source_fingerprint: str = ""
    output_fingerprint: str = ""
    reviewer: str = ""
    reviewed_at: str | None = None
    condition_results: list[ConditionResult] = Field(default_factory=list)


class Run(BaseModel):
    status: RunStatus = "idle"
    mode: Literal["demo", "copilot"] | None = None
    model: str | None = None
    current_requirement: str | None = None
    current_supplier: str | None = None
    pause_requested: bool = False
    error: str | None = None
    started_at: str | None = None
    updated_at: str = Field(default_factory=now)
    stage: Literal[
        "reading",
        "document_structuring",
        "requirement_deduplication",
        "comparison_planning",
        "mapping",
        "indexing",
        "comparing",
        "reviewing",
    ] = "comparing"
    current_document: str | None = None
    current_page: int | None = None
    id: str = Field(default_factory=lambda: str(uuid4()))
    reader_model: str | None = None
    context_tokens: int = 32_000
    reasoning_effort: str | None = Field(default=None, max_length=40)
    context_tier: Literal["default", "long_context"] = "default"
    reader_reasoning_effort: str | None = Field(default=None, max_length=40)
    reader_context_tier: Literal["default", "long_context"] = "default"
    reader_uses_evaluation_settings: bool = False
    requested_input_tokens: int | None = None
    requested_output_tokens: int | None = None
    context_reserve_tokens: int = 8192
    provider_input_tokens: int | None = None
    provider_output_tokens: int | None = None
    job_input_tokens: int | None = None
    output_tokens: int | None = None
    limits_source: str = "pending-model-discovery"
    analysis_mode: Literal["targeted", "exhaustive", "catalogue_batched"] = "targeted"
    comparison_policy: Literal["ten-by-hundred-v1"] = "ten-by-hundred-v1"
    comparison_batch_size: int = Field(default=10, ge=1, le=10)
    comparison_session_limit: int = Field(default=1000, ge=10, le=1000)
    mapping_model: str | None = None
    mapping_reasoning_effort: str | None = None
    mapping_context_tier: Literal["default", "long_context"] = "default"
    mapping_context_tokens: int = 32_000
    mapping_input_tokens: int = 4096
    mapping_output_tokens: int | None = None
    # Only for the points of the decision matrix; None uses the evaluation model.
    scoring_model: str | None = None
    scoring_reasoning_effort: str | None = None
    scoring_context_tier: Literal["default", "long_context"] = "default"
    scoring_context_tokens: int = 32_000
    scoring_input_tokens: int = 4096
    scoring_output_tokens: int | None = None
    scoring_provider_input_tokens: int | None = None
    text_concurrency: int = Field(default=1, ge=1, le=4)
    budget_strategy: BudgetStrategy = DEFAULT_BUDGET_STRATEGY
    input_token_factor: float = Field(default=1.0, ge=1, allow_inf_nan=False)


class Project(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    name: str
    is_demo: bool
    created_at: str = Field(default_factory=now)
    documents: list[Document]
    requirements: list[Requirement]
    suppliers: list[Supplier]
    results: list[Result] = Field(default_factory=list)
    run: Run = Field(default_factory=Run)
    catalog_requirements: list[Requirement] = Field(default_factory=list)
    matrix: MatrixConfiguration | None = None
    analysis: EvidenceState = Field(default_factory=EvidenceState)
    revision: int = 1
    history: list[dict] = Field(default_factory=list)


class StartRequest(BaseModel):
    mode: Literal["demo", "copilot"]
    model: str = Field(default="", max_length=120)
    consent: bool = False
    consent_scope: Literal["once", "remember", "profile"] = "once"
    reader_model: str | None = Field(default=None, max_length=120)
    reasoning_effort: str | None = Field(default=None, max_length=40)
    context_tier: Literal["default", "long_context"] = "default"
    reader_reasoning_effort: str | None = Field(default=None, max_length=40)
    reader_context_tier: Literal["default", "long_context"] = "default"
    job_input_tokens: int | None = Field(default=None, ge=4096)
    # Omission/null requests the selected provider's maximum. Explicit smaller
    # ceilings remain readable/usable for existing API clients and projects.
    output_tokens: int | None = Field(default=None, ge=1024)
    analysis_mode: Literal["targeted", "exhaustive", "catalogue_batched"] = "catalogue_batched"
    comparison_policy: Literal["ten-by-hundred-v1"] = "ten-by-hundred-v1"
    comparison_batch_size: int = Field(default=10, ge=1, le=10)
    comparison_session_limit: int = Field(default=1000, ge=10, le=1000)
    mapping_model: str | None = Field(default=None, max_length=120)
    mapping_reasoning_effort: str | None = Field(default=None, max_length=40)
    mapping_context_tier: Literal["default", "long_context"] = "default"
    scoring_model: str | None = Field(default=None, max_length=120)
    scoring_reasoning_effort: str | None = Field(default=None, max_length=40)
    scoring_context_tier: Literal["default", "long_context"] = "default"
    text_concurrency: int = Field(default=1, ge=1, le=4)
    budget_strategy: BudgetStrategy = DEFAULT_BUDGET_STRATEGY


class ActionRequest(BaseModel):
    action: Literal["pause", "cancel"]
