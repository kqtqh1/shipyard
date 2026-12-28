// Client for Shipyard's dashboard API (shipyard/api/dashboard.py), reached through the /api rewrite.
// Every value shown in the UI comes from these responses, which the server masks before sending.
// The UI renders them as plain React text, never as HTML.

export type Mode = "dry_run" | "live";

export interface Me {
  user: string;
  repo: string;
  mode: Mode;
  default_branch: string;
}

export interface PRSummary {
  number: number;
  title: string | null;
  author: string | null;
  head_ref: string | null;
  base_ref: string | null;
  html_url: string | null;
  additions: number | null;
  deletions: number | null;
  changed_files: number | null;
  head_sha: string | null;
  ci: "success" | "failure" | "pending" | "none";
  review: "approve" | "request_changes" | "comment" | null;
  triage: string[];
  status: "Merged" | "Would merge" | "Needs approval" | "Rejected" | "Blocked" | "Allowed" | "Waiting" | "Closed";
  rule_id: string | null;
  reasons: string[];
  labels: string[];
  updated_at: string | null;
}

export interface Approval {
  id: number;
  proposal_key: string;
  pr: number;
  title: string | null;
  head_sha: string;
  mode: Mode;
  rule_id: string | null;
  reasons: string[];
  state: "pending" | "approved" | "executed" | "rejected" | "stale" | "refused" | "failed" | "withdrawn";
  decided_by: string | null;
  decision_reason: string | null;
  decided_at: string | null;
  created_at: string;
}

export interface AuditEntry {
  id: number;
  at: string;
  kind: "webhook" | "agent" | "policy" | "execution" | "human";
  action: string;
  outcome: string | null;
  mode: Mode | null;
  delivery_id: string | null;
  pr: number | null;
  head_sha: string | null;
  actor: string | null;
  detail: Record<string, unknown> | null;
}

export interface AgentRun {
  id: number;
  delivery_id: string;
  pr: number;
  head_sha: string;
  role: string;
  model: string;
  total_tokens: number | null;
  latency_ms: number;
  error: string | null;
  created_at: string;
  tool_calls?: unknown[] | null;
  output?: Record<string, unknown> | null;
}

export interface Workflow {
  workflow: string;
  run_id: number;
  attempt: number;
  status: string | null;
  conclusion: string | null;
}

export interface Finding {
  file: string;
  line: number | null;
  severity: string;
  category: string;
  title: string;
  explanation: string;
  suggestion?: string | null;
  source?: string;
}

export interface Triage {
  category: string;
  result: {
    failing_job: string;
    failing_step: string | null;
    category: string;
    confidence: number;
    acted: boolean;
    root_cause: string;
    evidence: string[];
    suspected_file?: string | null;
    suspected_line?: number | null;
    suggested_fix?: string | null;
    fix_command?: string | null;
    lint_rules?: string[];
    conflicting_pins?: string[];
  };
}

export interface Decision {
  id: number;
  delivery_id: string | null;
  head_sha: string;
  action: string;
  outcome: "ALLOW" | "NEEDS_APPROVAL" | "BLOCK";
  rule_id: string;
  reasons: string[];
  labels: string[];
  created_at: string;
}

export interface Execution {
  id: number;
  action: string;
  state: string;
  attempts: number;
  head_sha: string;
  error: string | null;
  updated_at: string;
}

export interface PRTrace extends PRSummary {
  ci_detail: { state: string; workflows: Workflow[] };
  review_detail: {
    verdict: string;
    revision: number;
    complete: number;
    result: { summary: string; findings: Finding[]; verdict_reasons: string[] };
  } | null;
  triage_detail: Triage[];
  approvals: Approval[];
  decisions: Decision[];
  executions: Execution[];
  agent_runs: AgentRun[];
  timeline: AuditEntry[];
  injection_suspected: boolean;
  protected_path: boolean;
}

export interface Overview {
  counts: { pull_requests: number; awaiting_approval: number; ci_failures: number; blocked: number };
  pending: Approval[];
  agent_runs: AgentRun[];
  recent: PRSummary[];
}

export interface PolicyView {
  source: string;
  text: string | null;
  problem: string | null;
  policy: {
    merge: {
      protected_paths: string[];
      large_pr_lines: number;
      auto_merge: { enabled: boolean; allowed_paths: string[]; max_changed_lines: number };
    };
    ci_triage?: { rerun: { allowed_categories: string[]; max_reruns_per_run: number }; min_confidence_to_act: number };
  } | null;
  merge_rules: { rule_id: string; condition: string; outcome: "ALLOW" | "NEEDS_APPROVAL" | "BLOCK" }[];
}

export interface ApprovalOutcome {
  approval_id: number;
  status: "merged" | "dry_run" | "rejected" | "refused" | "failed";
  reason: string;
  rule_id: string | null;
}

// Called when a signed-in request comes back 401 (session expired, or the server restarted).
let onSignedOut: (() => void) | null = null;
export function setSignedOutHandler(handler: (() => void) | null) {
  onSignedOut = handler;
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`/api${path}`, {
    ...init,
    credentials: "same-origin",
    cache: "no-store",
    headers: {
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...(init?.method && init.method !== "GET" ? { "X-Shipyard-Request": "1" } : {}),
      ...init?.headers,
    },
  });
  if (!response.ok) {
    let detail = response.statusText;
    try {
      const body = await response.json();
      if (typeof body?.detail === "string") detail = body.detail;
    } catch {
      /* not JSON */
    }
    if (response.status === 401 && path !== "/auth/login" && path !== "/auth/me") onSignedOut?.();
    throw new ApiError(response.status, detail);
  }
  return response.json() as Promise<T>;
}

export const api = {
  me: () => call<Me>("/auth/me"),
  login: (username: string, password: string) =>
    call<{ user: string }>("/auth/login", { method: "POST", body: JSON.stringify({ username, password }) }),
  logout: () => call<{ ok: boolean }>("/auth/logout", { method: "POST" }),
  overview: () => call<Overview>("/overview"),
  prs: () => call<PRSummary[]>("/prs"),
  pr: (number: number) => call<PRTrace>(`/prs/${number}`),
  approvals: () => call<{ pending: Approval[]; resolved: Approval[] }>("/approvals"),
  approve: (id: number) => call<ApprovalOutcome>(`/approvals/${id}/approve`, { method: "POST" }),
  reject: (id: number, reason: string) =>
    call<ApprovalOutcome>(`/approvals/${id}/reject`, { method: "POST", body: JSON.stringify({ reason }) }),
  activity: (kind?: string, before?: number) => {
    const query = new URLSearchParams();
    if (kind) query.set("kind", kind);
    if (before) query.set("before", String(before));
    const qs = query.toString();
    return call<AuditEntry[]>(`/activity${qs ? `?${qs}` : ""}`);
  },
  policy: () => call<PolicyView>("/policy"),
};

// -- display helpers ---------------------------------------------------------------------------

export const short = (sha: string | null | undefined) => (sha ? sha.slice(0, 7) : "—");

export function ago(iso: string | null | undefined): string {
  if (!iso) return "—";
  const seconds = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} hr ago`;
  return `${Math.floor(seconds / 86400)} d ago`;
}

/** Time of day for today's entries; date and time for older ones. */
export function clock(iso: string | null | undefined): string {
  if (!iso) return "";
  const at = new Date(iso);
  const time = at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  if (at.toDateString() === new Date().toDateString()) return time;
  return `${at.toLocaleDateString([], { month: "short", day: "numeric" })} ${time}`;
}

export const CI_LABEL: Record<PRSummary["ci"], string> = {
  success: "Passed",
  failure: "Failed",
  pending: "Running",
  none: "No CI yet",
};

export const REVIEW_LABEL: Record<string, string> = {
  approve: "Approved",
  request_changes: "Changes requested",
  comment: "Commented",
};

export const KIND_LABEL: Record<AuditEntry["kind"], string> = {
  webhook: "Webhook",
  agent: "Agent",
  policy: "Policy",
  execution: "Execution",
  human: "Human",
};
