// Readable text for audit rows. Every value here was masked by the server before it was sent.
import { short, type AuditEntry } from "@/lib/api";

export type Tone = "good" | "bad" | "warn" | "neutral";

const TONES: Record<Exclude<Tone, "neutral">, string[]> = {
  good: ["merged", "would merge", "allowed", "allow", "passed", "success", "approved", "approve", "ok", "done",
         "verified", "executed", "sent", "succeeded"],
  bad: ["blocked", "block", "failed", "failure", "rejected", "refused", "error", "changes requested",
        "request_changes"],
  warn: ["needs approval", "needs_approval", "running", "pending", "waiting", "stale", "processing", "queued",
         "commented", "comment", "in_progress", "retry"],
};

/** Colour for a status word. The word itself is always shown too, so colour is never the only signal. */
export function toneOf(value: string | null | undefined): Tone {
  const v = (value ?? "").trim().toLowerCase();
  for (const [tone, words] of Object.entries(TONES) as [Tone, string[]][]) if (words.includes(v)) return tone;
  return "neutral";
}

export const ROLE_LABEL: Record<string, string> = { pr_review: "PR Review", ci_triage: "CI Triage" };

const text = (v: unknown) => (typeof v === "string" && v ? v : null);

// Idempotency keys: [action:]owner/repo#pr[@<40-hex sha>][:what[:...]]. Shown as the action alone: the
// row already shows the commit SHA, and the full key is in the tooltip.
const KEY = /\b(?:([a-z_]+):)?[\w.-]+\/[\w.-]+#\d+(?:@[0-9a-f]{40})?(?::([\w-]+)\S*)?/g;

/** Long machine strings shortened for display; the full text goes in a tooltip. */
export function compact(text: string): string {
  return text
    .replace(KEY, (whole, prefix?: string, what?: string) => prefix ?? what ?? whole)
    .replace(/\S{60,}/g, (long) => `${long.slice(0, 40)}…`);
}

/** Full detail line, for the tooltip. */
export function detailText(e: AuditEntry): string {
  const d = e.detail ?? {};
  const parts: string[] = [];
  const rule = text(d.rule_id);
  if (rule) parts.push(rule);
  const model = text(d.model);
  if (model) parts.push(model);
  if (typeof d.latency_ms === "number") parts.push(`${(d.latency_ms / 1000).toFixed(1)}s`);
  if (typeof d.total_tokens === "number") parts.push(`${d.total_tokens.toLocaleString()} tokens`);
  const firstReason = Array.isArray(d.reasons) ? text(d.reasons[0]) : null;
  for (const v of [text(d.reason), text(d.detail), firstReason, text(d.error)]) if (v) parts.push(v);
  if (e.actor) parts.push(`by ${e.actor}`);
  if (e.head_sha) parts.push(short(e.head_sha));
  // an execution's detail often repeats its rule id: show each part once
  const kept = [...new Set(parts)];
  return kept.join(" · ");
}

export function eventText(e: AuditEntry): string {
  // webhook actions are GitHub event names (pull_request.opened): keep them as GitHub writes them
  return e.kind === "webhook" ? e.action : e.action.replaceAll("_", " ");
}
