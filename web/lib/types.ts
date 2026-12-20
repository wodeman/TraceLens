// Shapes returned by the Tracedown API (server/tracedown_server/api).

export type { Fault, FaultPreview, ReplayPlan, Report, RootCause, RunDetail, RunList, RunSummary, Span }
  from "./api-types.generated";

export type Outcome = string;

export interface GraphNode { id: string; type: string; label: string; calls: number; errors: number; runs?: number; error_rate?: number }
export interface GraphEdge { source: string; target: string; calls: number; errors: number; steps?: number[]; kind?: string }
export interface AgentGraph { nodes: GraphNode[]; edges: GraphEdge[]; runs?: number }

export interface ClaimEvidence { unit: string; kind: string; source: string; step: number; span_id: string; score: number; matched: string[]; stale: boolean }
export interface Claim { id: string; text: string; start: number; end: number; label: string; score: number; rationale: string; evidence: ClaimEvidence[]; origin: { step: number; span_id: string } | null }
export interface Claims {
  answer: string;
  claims: Claim[];
  segments: { start: number; end: number; claim: string | null; support: number | null }[];
  summary: { claims: number; supported: number; partial: number; stale: number; unsupported: number; contradicted: number; hallucination_score: number; judge: boolean };
}

export interface Incident {
  template?: string; activity?: "quiet" | "sporadic" | "recurring" | "burst";
  runs_5m?: number; runs_1h?: number; regressions?: number;
  id: number; project: string; signature: string; agent: string; category: string; target: string | null; title: string;
  root_cause: string; suggested_fix: string; status: string; severity: string; run_count: number;
  first_seen: number; last_seen: number; resolved_at: number | null;
  timeline?: { events: { at: number; kind: string; detail: Record<string, unknown> }[]; runs_per_hour: { hour_unix: number; runs: number }[] };
  affected_runs?: string[];
}

export interface DriftReport {
  id: number; project: string; agent: string; dimension: string; baseline: string; candidate: string;
  verdict: string; severity: string; created_at: number;
  report: {
    headline: string; signals: string[]; runs: { a: number; b: number };
    success_rate: { a: number; b: number; p_value: number | null };
    tool_mix?: { jsd: number; tools: { tool: string; calls_per_run_a: number; calls_per_run_b: number; error_rate_a: number | null; error_rate_b: number | null; status: string }[] };
    steps?: { a: number; b: number; change: number }; tokens?: { a: number; b: number; change: number }; duration_ms?: { a: number; b: number; change: number };
    root_causes?: { a: Record<string, number>; b: Record<string, number> };
    examples?: { a: string[]; b: string[] };
  };
}

export interface AgentStats {
  runs: number; successes: number; failures: number; success_rate: number | null; failure_rate: number | null;
  latency_ms: { p50: number | null; p95: number | null }; steps_per_run: number | null;
  tokens: { total: number; per_run: number | null };
  cost_usd: { total: number; per_task: number | null; per_successful_task: number | null; runs_without_price: number };
  hallucination_rate: number | null; response_quality: number | null; feedback_score: number | null;
  top_root_causes: [string, number][];
}
export interface Analytics {
  window_days: number; project: string | null; agent: string | null; overall: AgentStats; agents: Record<string, AgentStats>;
  tools: { tool: string; calls: number; errors: number; error_rate: number; latency_ms: { p50: number; p95: number } }[];
  retrieval: { source: string; queries: number; empty_rate: number; low_score_rate: number; stale_rate: number; avg_max_score: number | null; reached_answer_rate: number | null }[];
  daily: { day: string; runs: number; failures: number; cost_usd: number; cost_by_agent?: Record<string, number> }[];
  models?: { model: string; calls: number; input_tokens: number; output_tokens: number; cost_usd: number | null; unpriced_calls: number }[];
  prices_configured: string[];
}

export interface DiffRow { step: number; change: string; a: { name: string; kind: string; status: string; output: string | null } | null; b: { name: string; kind: string; status: string; output: string | null } | null }
export interface Diff { a: string; b: string; outcome_a: Outcome; outcome_b: Outcome; first_divergence: number | null; steps: DiffRow[] }
