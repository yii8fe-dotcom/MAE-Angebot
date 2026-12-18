export const groupNames: Record<string, string> = {
  quality: "Qualität",
  performance: "Leistung",
  service: "Service",
  supplier: "Lieferant",
};
export type CellSource = {
  sheet: string;
  cell?: string;
  address?: string;
  value?: unknown;
  [key: string]: unknown;
};
export type Criterion = {
  id: string;
  profile_id: string;
  position: string;
  group_id: string;
  title: string;
  explanation: string;
  example: string;
  source: CellSource[];
  active: boolean;
  must: boolean;
  rubric: string;
  rubric_default_version?: string | null;
  requirement_ids: string[];
};
export type MaterialProfile = {
  id: string;
  name: string;
  criteria: Criterion[];
  mandatory?: MandatoryCriterion[] | null;
  [key: string]: unknown;
};
export type MatrixTemplate = {
  current_criteria?: Criterion[];
  profiles: MaterialProfile[];
  selected_profile_id?: string;
  name?: string;
  warnings?: string[];
  [key: string]: unknown;
};
export type WeightScenario = {
  id: string;
  name: string;
  main: Record<string, number | null>;
  sub: Record<string, number | null>;
  mode: "direct" | "pairwise";
  rules: { supplier_min: number; fixed_main: Record<string, number> };
  pairwise_main: Record<string, number>;
  pairwise_sub: Record<string, Record<string, number>>;
};
export type ScoreReview = {
  supplier_id: string;
  criterion_id: string;
  points: number | null;
  rationale: string;
  confirmed: boolean;
  manual?: boolean;
  warnings?: string[];
};
export type WeightAdviceItem = {
  criterion_id: string;
  importance: "much_lower" | "lower" | "same" | "higher" | "much_higher";
  reason: string;
  requirement_ids: string[];
  /** Share when the suggestion was requested, and the factor of its importance. */
  weight: number;
  factor: number;
  suggested_weight: number;
};
export type WeightAdvice = {
  status: "idle" | "running" | "completed" | "failed";
  error?: string | null;
  outdated?: boolean;
  /** Scenario whose weights the suggestion starts from. */
  scenario_id?: string | null;
  items?: WeightAdviceItem[];
  skipped?: { criterion_id: string; cause: "no_requirements" | "zero_weight" | "no_counterpart" }[];
};
export type MandatoryCriterion = {
  id: string;
  title: string;
  source: CellSource[];
  active: boolean;
};
export type ManualRequirement = {
  id: string;
  title: string;
  text: string;
  priority: "Muss" | "Soll";
  criterion_ids: string[];
};
export type StandardSnapshot = {
  revision: number;
  template_sha256: string;
  additions: Record<
    string,
    {
      criteria: Criterion[];
      mandatory: MandatoryCriterion[];
      requirements: ManualRequirement[];
      weights: WeightScenario | null;
    }
  >;
  profiles?: MaterialProfile[];
};
export type StandardProfile = {
  id: string;
  name: string;
  /** Saved from a comparison on this computer; can be removed again. */
  custom?: boolean;
  criteria: Criterion[];
  mandatory: MandatoryCriterion[];
  requirements: ManualRequirement[];
  weights: WeightScenario;
};
export type StandardCatalogue = {
  revision: number;
  source: string;
  profiles: StandardProfile[];
};
export type CustomProfileResult = {
  revision: number;
  profile_id: string;
  name: string;
};
export type StandardPromotion = {
  revision: number;
  criteria: Criterion[];
  mandatory: MandatoryCriterion[];
  requirements: ManualRequirement[];
};
export type MandatoryReview = {
  supplier_id: string;
  mandatory_id: string;
  status: "fulfilled" | "not_fulfilled" | "not_evidenced" | "unclear";
  rationale: string;
  confirmed: boolean;
};
export type MatrixConfiguration = {
  template: MatrixTemplate;
  profile_id: string;
  criteria: Criterion[];
  scenarios: WeightScenario[];
  active_scenario_id: string;
  scores: ScoreReview[];
  mandatory: MandatoryCriterion[];
  mandatory_reviews: MandatoryReview[];
  max_malus: number;
  revision: number;
  history: Array<Record<string, unknown>>;
  standard_snapshot?: StandardSnapshot | null;
  manual_requirements?: ManualRequirement[];
};
export type DecisionContribution = {
  criterion_id: string;
  points?: number | null;
  contribution?: number | null;
  weight?: number | null;
  status?: string;
  confirmed?: boolean;
  [key: string]: unknown;
};
export type DecisionRow = {
  supplier_id: string;
  name?: string;
  supplier_name?: string;
  eligibility: string;
  score: number | null;
  malus: number | null;
  rank: number | null;
  contributions: DecisionContribution[];
  missing_criteria: string[];
  warnings: string[];
  ready?: boolean;
  scoring_coverage?: number;
  ranking_score?: number | null;
  provisional?: boolean;
};
export type DecisionSummary = {
  scores_outdated?: string[];
  scenario_id: string;
  rows: DecisionRow[];
  warnings: string[];
  complete: boolean;
  comparison_coverage?: number;
  comparison_criterion_ids?: string[];
  criteria_without_best?: string[];
  provisional?: boolean;
};
export type ProfilePreview = {
  added: unknown[];
  removed: unknown[];
  changed: unknown[];
  configuration: MatrixConfiguration;
};
