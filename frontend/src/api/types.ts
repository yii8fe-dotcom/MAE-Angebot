import type { MatrixConfiguration } from "./matrixTypes";
export type Status =
  "fulfilled" | "partial" | "not_fulfilled" | "not_evidenced" | "contradictory";
export type Section = { id: string; label: string; text: string; kind?: string; page_number?: number | null;
  source_part?: string; source_path?: string; parent_id?: string | null; related_ids?: string[] };
export type Doc = {
  id: string;
  name: string;
  kind: "catalog" | "reference" | "offer";
  sections: Section[];
  sha256: string;
  size: number;
  warnings: string[];
  reader: "text" | "copilot_vision" | "pdf_extractor";
  page_count: number;
  read_complete: boolean;
  reader_model: string | null;
  supplier_id?: string | null;
  replaces_document_id?: string | null;
  active?: boolean;
  original_path?: string | null;
  importer_version?: string;
  images?: { id: string; section_id: string; status: "pending" | "completed" | "unsupported";
    asset_part: string; sha256: string; reason: string; description: string;
    transcription: string; uncertainties: string[] }[];
  unprocessed_objects?: { element_id: string; reason: string }[];
};
export type Requirement = {
  id: string;
  title: string;
  text: string;
  category: string;
  priority: string;
  source: string;
  criterion_ids?: string[];
  evidence?: { document_id: string; section_id: string; quote: string }[];
  conditions?: string;
  comparison_uncertainty?: string;
  // Display only, set in the browser (requirementOrder.ts); never sent back.
  reference?: string;
  source_label?: string | null;
};
export type Supplier = {
  id: string;
  name: string;
  internal_notes?: string;
  document_id: string;
  document_ids?: string[];
};
export type Result = {
  requirement_id: string;
  supplier_id: string;
  status: Status;
  rationale: string;
  evidence: { document_id: string; section_id: string; quote: string }[];
  clarification: string;
  mode: string;
  model: string;
  prompt_version: string;
  created_at: string;
  reviewer?: string | null;
  reviewed_at?: string | null;
};
export type Project = {
  revision?: number;
  id: string;
  name: string;
  is_demo: boolean;
  created_at: string;
  documents: Doc[];
  requirements: Requirement[];
  suppliers: Supplier[];
  results: Result[];
  matrix?: MatrixConfiguration | null;
  analysis?: {
    scores_outdated?: string[];
    processing_issues?: Record<string, { id: string; phase: string; unit_key: string;
      status: "failed" | "blocked" | "warning" | "resolved"; reason: string; attempts: number;
      document_id?: string | null; requirement_id?: string | null; supplier_id?: string | null;
      criterion_id?: string | null; job_id?: string | null }>;
    stages?: Record<string, { status: "running" | "partial" | "completed"; runtime_seconds: number;
      issue_ids: string[] }>;
    effective_job_output_limits?: number[];
    metrics?: Record<string, number>;

    job_counts?: Record<string, number>;
    coverage_counts?: Record<string, number>;
    coverage_completed_counts?: Record<string, number>;
    covered_sections?: number;
    jobs?: Record<
      string,
      {
        id: string;
        kind: string;
        status: string;
        attempts?: number;
        error?: string | null;
      }
    >;
    coverage?: Record<
      string,
      {
        document_id: string;
        section_id: string;
        phase: string;
        complete: boolean;
      }
    >;
    reference_complete?: boolean;
    offers_complete?: boolean;
    unassigned_requirement_ids?: string[];
    review_required?: string[];
    warnings?: string[];
    planned_comparison_packets?: number;
    comparison_progress?: {
      requirements_total: number; requirements_processed: number; valid_results: number; open_pairs: number;
      packets_planned: number; packets_processed: number; sessions_this_run: number; calls_this_run: number;
      corrections_this_run: number; cache_reported_calls: number; cache_unknown_calls: number;
      cache_read_tokens: number | null; input_tokens: number | null; output_tokens: number | null;
    };
    document_plans?: Record<string, { document_id: string; fingerprint: string;
      groups: { topic: string; role: string; primary_ids: string[]; context_ids: string[]; uncertainty: string }[];
      uncertainties: string[] }>;
  };
  run: {
    status:
      "idle" | "running" | "paused" | "completed" | "completed_with_warnings" | "failed" | "cancelled";
    mode: "demo" | "copilot" | null;
    model: string | null;
    reader_model?: string | null;
    mapping_model?: string | null;
    mapping_reasoning_effort?: string | null;
    mapping_context_tier?: ContextTier;
    scoring_model?: string | null;
    scoring_reasoning_effort?: string | null;
    scoring_context_tier?: ContextTier;
    text_concurrency?: number;
    requested_input_tokens?: number;
    requested_output_tokens?: number | null;
    job_input_tokens?: number;
    output_tokens?: number | null;
    context_tokens?: number;
    context_reserve_tokens?: number;
    limits_source?: string;
    id?: string;
    reasoning_effort?: string | null;
    context_tier?: ContextTier;
    reader_reasoning_effort?: string | null;
    reader_context_tier?: ContextTier;
    reader_uses_evaluation_settings?: boolean;
    analysis_mode?: "targeted" | "exhaustive" | "catalogue_batched";
    comparison_batch_size?: number;
    comparison_session_limit?: number;
    current_requirement: string | null;
    current_supplier: string | null;
    pause_requested: boolean;
    error: string | null;
    started_at: string | null;
    updated_at: string;
    stage:
      | "reading"
      | "document_structuring"
      | "requirement_deduplication"
      | "comparison_planning"
      | "comparing"
      | "mapping"
      | "indexing"
      | "retrieving"
      | "reviewing";
    current_document: string | null;
    current_page: number | null;
  };
};
export type ContextTier = "default" | "long_context";
export type ModelOptions = {
  reasoning_effort: string | null;
  context_tier: ContextTier;
};
export type CopilotModel = {
  id: string;
  name: string;
  vision: boolean | null;
  supported_reasoning_efforts?: string[];
  default_reasoning_effort?: string | null;
  context_tiers?: { id: ContextTier; context_tokens: number | null; max_prompt_tokens?: number | null }[];
  notices?: string[];
};
export type TraceValue = string | number | boolean | null | TraceValue[] | { [key: string]: TraceValue };
export type ConnectionTraceStep = {
  key: string;
  title: string;
  status: "ok" | "warning" | "failed" | "info" | "skipped";
  summary: string;
  facts: Record<string, TraceValue>;
  after_seconds: number;
};
/** Step-by-step record of one connection check, with its cause and fix. */
export type ConnectionTrace = {
  id: string;
  started_at: string;
  release: string | null;
  connected: boolean;
  steps: ConnectionTraceStep[];
  verdict: { category: string; cause: string; fix: string } | null;
  text: string;
};
export type Connection = {
  configured: boolean;
  connected: boolean;
  models: CopilotModel[];
  catalogue_available?: boolean;
  message: string;
  trace?: ConnectionTrace;
  /** Random id that changes whenever the token changes; never derived from it. */
  credential?: string;
  profile_consent?: boolean;
};
export type HistoryItem = {
  id: string;
  name: string;
  is_demo: boolean;
  status: string;
  completed: number;
  created_at: string;
};
export type View =
  "matrix" | "decision" | "documents" | "workflow" | "connection" | "chat";
export type Detail = { requirement: Requirement; supplier: Supplier };
export const labels: Record<Status, string> = {
  fulfilled: "Erfüllt",
  partial: "Teilweise",
  not_fulfilled: "Nicht erfüllt",
  not_evidenced: "Nicht belegt",
  contradictory: "Widersprüchlich",
};
export const runLabels: Record<Project["run"]["status"], string> = {
  idle: "Bereit zur Analyse",
  running: "Analyse läuft",
  paused: "Pausiert",
  completed: "Analyse abgeschlossen",
  completed_with_warnings: "Fertig mit offenen Punkten",
  failed: "Unterbrochen",
  cancelled: "Gestoppt",
};
export const readerLabels = {
  text: "Textimport",
  copilot_vision: "Copilot · visuelles Lesen",
  pdf_extractor: "Lokaler PDF-Extractor",
};

/** Sums of what Copilot reported; cache is part of the input, reasoning part of the output. */
export type TokenTotals = {
  calls: number;
  incomplete_calls: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  /** AI Credits, the unit Copilot is billed in; null when Copilot reported none. */
  credits: number | null;
  credit_calls: number;
  areas: { area: string; calls: number; total_tokens: number; credits: number | null }[];
};
export type TokenUsageSummary = {
  available: boolean;
  since: string | null;
  comparison: TokenTotals | null;
  today: TokenTotals | null;
  month: TokenTotals | null;
};
type MeasuredCalls = { calls: number; total_tokens: number; credits: number | null; credit_calls: number };
/** seconds: parallel calls count once. models: what Copilot reported, also for automatic choice. */
export type MeasuredStep = MeasuredCalls & { step: string; seconds: number | null; models: string[] };
export type MeasuredRun = MeasuredCalls & {
  run_id: string;
  started_at: string;
  status: Exclude<Project["run"]["status"], "idle"> | "interrupted";
  /** null while the run is active, and after the application was closed during it. */
  seconds: number | null;
  settings: Record<"evaluation" | "reading" | "mapping" | "scoring", ModelOptions & { model: string | null }>
    & { text_concurrency: number };
  steps: MeasuredStep[];
};
export type RunMeasurements = { available: boolean; runs: MeasuredRun[]; outside: MeasuredStep[] };
/** A statement of the specification that no requirement refers to; found without a model. */
export type UncoveredStatement = {
  document_id: string; document_name: string; section_id: string; label: string; text: string;
  reason: "binding" | "measure";
};
export type UncoveredStatements = { available: boolean; checked: number; places: UncoveredStatement[] };
