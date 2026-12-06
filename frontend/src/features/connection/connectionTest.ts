import { api } from "../../api/api";
import type { ModelOptions } from "../../api/types";

export type Transport = "http" | "websocket";
type TransportReport = {
  mode?: string;
  model_advertises_websocket?: boolean | null;
  websocket?: {
    attempts: number; opened: number; failed: number; failure_reasons: string[] | Record<string, number>;
    pings_sent: number; pongs_received: number; max_seconds_without_frames: number | null;
    closed_abnormally: number | boolean;
  };
  http?: { requests: number; failures: number; completed_model_request_max_gap_seconds?: number | null };
  fallback_to_http?: boolean;
  fallback_reason?: string | null;
  verdict?: string;
};
export type TransportResult = {
  transport: Transport;
  success: boolean;
  total_seconds: number;
  first_sdk_event_seconds: number | null;
  first_content_seconds: number | null;
  longest_silence_seconds: number;
  delivered_silence_seconds: number;
  drops: number;
  drop_silences_seconds: (number | null)[];
  provider_failure_reason: string | null;
  cleanup_failed: boolean;
  transport_report: TransportReport;
  verdict: string;
};
export type ConnectionTestState = {
  phase: "idle" | "running" | "completed" | "failed";
  current_transport: Transport | null;
  elapsed_seconds: number;
  results: Partial<Record<Transport, TransportResult>>;
  verdict: string;
};

const path = "/api/copilot/connection-test";
export const getConnectionTest = (signal?: AbortSignal) => api<ConnectionTestState>(path, { signal });
export const startConnectionTest = (projectId: string, model: string, options: ModelOptions) =>
  api<ConnectionTestState>(path, {
    method: "POST", body: JSON.stringify({ project_id: projectId, model, options }),
  });
