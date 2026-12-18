"""Versioned matrix configuration, separate from documentary fulfilment judgments."""

from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

GROUPS = ("quality", "performance", "service", "supplier")


class MatrixModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class CellSource(MatrixModel):
    sheet: str
    cell: str
    value: Any = None
    formula: str | None = None
    cached_value: Any = None


class Criterion(MatrixModel):
    id: str
    key: str = ""
    profile_id: str
    position: str
    group_id: str
    title: str
    explanation: str = ""
    example: str = ""
    source: list[CellSource] = Field(default_factory=list)
    active: bool = True
    must: bool = False
    rubric: str = ""
    rubric_default_version: str | None = None
    requirement_ids: list[str] = Field(default_factory=list)


class WeightRules(MatrixModel):
    supplier_min: float = Field(default=0, ge=0, le=1)
    fixed_main: dict[str, float] = Field(default_factory=dict)


class WeightScenario(MatrixModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    name: str = "Projektgewichtung"
    main: dict[str, float] = Field(default_factory=dict)
    sub: dict[str, float] = Field(default_factory=dict)
    mode: Literal["direct", "pairwise"] = "direct"
    rules: WeightRules = Field(default_factory=WeightRules)
    pairwise_main: dict[str, int] = Field(default_factory=dict)
    pairwise_sub: dict[str, dict[str, int]] = Field(default_factory=dict)


class MandatoryCriterion(MatrixModel):
    id: str
    key: str = ""
    title: str
    source: list[CellSource] = Field(default_factory=list)
    active: bool = True


class MaterialProfile(MatrixModel):
    id: str
    name: str
    index: int
    criteria: list[Criterion]
    base_profile_id: str | None = None
    weights: WeightScenario | None = None
    mandatory: list[MandatoryCriterion] | None = None


class ScoreReview(MatrixModel):
    supplier_id: str
    criterion_id: str
    points: float | None = Field(default=None, ge=0, le=10)
    rationale: str = ""
    confirmed: bool = False
    # Set by a person's correction: the value is kept when points are assigned again.
    manual: bool = False
    warnings: list[str] = Field(default_factory=list)

    @property
    def explanation(self) -> str:
        """The exported reason; the app's Kriterienmatrix shows the same text."""
        return "\n".join([self.rationale, *self.warnings]).strip()


class MandatoryReview(MatrixModel):
    supplier_id: str
    mandatory_id: str
    status: Literal["fulfilled", "not_fulfilled", "not_evidenced", "unclear"] = "unclear"
    rationale: str = ""
    confirmed: bool = False


class MatrixTemplate(MatrixModel):
    id: str
    filename: str
    sha256: str
    profiles: list[MaterialProfile]
    selected_profile_id: str
    current_criteria: list[Criterion]
    initial_weights: WeightScenario
    mandatory: list[MandatoryCriterion]
    warnings: list[str] = Field(default_factory=list)
    provenance: list[CellSource] = Field(default_factory=list)


class ManualRequirement(MatrixModel):
    id: str = Field(pattern=r"^manual-[a-zA-Z0-9-]+$", max_length=100)
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=20000)
    priority: Literal["Muss", "Soll"] = "Soll"
    criterion_ids: list[str] = Field(default_factory=list, max_length=250)


class ProfileAdditions(MatrixModel):
    criteria: list[Criterion] = Field(default_factory=list)
    mandatory: list[MandatoryCriterion] = Field(default_factory=list)
    requirements: list[ManualRequirement] = Field(default_factory=list)
    weights: WeightScenario | None = None


class StandardSnapshot(MatrixModel):
    revision: int = Field(default=1, ge=1)
    template_sha256: str
    additions: dict[str, ProfileAdditions] = Field(default_factory=dict)
    # Profiles saved from a comparison on this computer; older snapshots have none.
    profiles: list[MaterialProfile] = Field(default_factory=list)


class MatrixConfiguration(MatrixModel):
    template: MatrixTemplate
    profile_id: str
    criteria: list[Criterion]
    scenarios: list[WeightScenario]
    active_scenario_id: str
    scores: list[ScoreReview] = Field(default_factory=list)
    mandatory: list[MandatoryCriterion] = Field(default_factory=list)
    mandatory_reviews: list[MandatoryReview] = Field(default_factory=list)
    max_malus: float = Field(default=0.05, ge=0, le=1)
    revision: int = Field(default=1, ge=1)
    history: list[dict[str, Any]] = Field(default_factory=list)
    standard_snapshot: StandardSnapshot | None = None
    manual_requirements: list[ManualRequirement] = Field(default_factory=list, max_length=250)


class CriterionContribution(MatrixModel):
    criterion_id: str
    points: float | None
    weight: float
    contribution: float | None
    confirmed: bool


class SupplierDecision(MatrixModel):
    supplier_id: str
    name: str
    # flagged: the analysis found a Muss violation in the offer; the supplier stays
    # ranked and visibly marked. excluded: a violation confirmed by a person.
    eligibility: Literal["eligible", "flagged", "excluded", "unclear"]
    score: float | None = None
    scoring_coverage: float = Field(default=0, ge=0, le=1)
    ranking_score: float | None = None
    provisional: bool = True
    malus: float | None = None
    rank: int | None = None
    contributions: list[CriterionContribution] = Field(default_factory=list)
    missing_criteria: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    ready: bool = False


class DecisionSummary(MatrixModel):
    scenario_id: str
    rows: list[SupplierDecision]
    warnings: list[str] = Field(default_factory=list)
    complete: bool = False
    provisional: bool = True
    comparison_coverage: float = Field(default=0, ge=0, le=1)
    comparison_criterion_ids: list[str] = Field(default_factory=list)
    # Active criteria with points where no supplier has the required best value 10.
    criteria_without_best: list[str] = Field(default_factory=list)
    # Inputs changed since the last point assignment; a new analysis run updates them.
    scores_outdated: list[str] = Field(default_factory=list)
