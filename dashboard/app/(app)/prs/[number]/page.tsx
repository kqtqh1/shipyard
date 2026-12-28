"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { useRepoLabel, useSession } from "@/components/session";
import { ErrorNote, Hero, Loading, Modal, StatusPill, StatusText, Toast } from "@/components/ui";
import {
  ApiError, CI_LABEL, KIND_LABEL, REVIEW_LABEL, api, clock, short,
  type AgentRun, type Approval, type ApprovalOutcome, type PRTrace,
} from "@/lib/api";
import { ROLE_LABEL, compact, detailText, eventText } from "@/lib/format";

type Tab = "Trace" | "Review" | "CI" | "Policy";
const TABS: Tab[] = ["Trace", "Review", "CI", "Policy"];

function outcomeMessage(pr: number, o: ApprovalOutcome): string {
  switch (o.status) {
    case "merged": return `PR #${pr} merged.`;
    case "dry_run": return `Dry run: PR #${pr} would merge. Nothing was sent to GitHub.`;
    case "rejected": return `PR #${pr} rejected.`;
    case "refused": return `Approval refused: ${o.reason}`;
    default: return `Merge failed: ${o.reason}`;
  }
}

function TraceTab({ t }: { t: PRTrace }) {
  if (t.timeline.length === 0) return <p className="sub">No events recorded for this pull request yet.</p>;
  return (
    <ul className="timeline">
      {t.timeline.map((e) => (
        <li key={e.id}>
          <time title={e.at}>{clock(e.at)}</time>
          <strong>
            {KIND_LABEL[e.kind]}: {eventText(e)}
            {e.outcome && <> · <StatusText value={e.outcome} /></>}
          </strong>
          <div className="sub detail" title={detailText(e)}>{compact(detailText(e)) || "—"}</div>
        </li>
      ))}
    </ul>
  );
}

function ReviewTab({ t }: { t: PRTrace }) {
  const r = t.review_detail;
  if (!r) return <p className="sub">No review recorded for commit {short(t.head_sha)}.</p>;
  const verdict = REVIEW_LABEL[r.verdict] ?? r.verdict;
  return (
    <>
      <h3>Review verdict: {verdict}</h3>
      <p className="sub">Revision {r.revision} · commit {short(t.head_sha)}{r.complete ? "" : " · incomplete diff"}</p>
      <p>{r.result.summary}</p>
      {(r.result.verdict_reasons ?? []).length > 0 && (
        <ul className="sub">{(r.result.verdict_reasons ?? []).map((v, i) => <li key={i}>{v}</li>)}</ul>
      )}
      {(r.result.findings ?? []).length === 0 ? (
        <p className="sub">No findings.</p>
      ) : (
        (r.result.findings ?? []).map((f, i) => (
          <div className="actionbox finding" key={i}>
            <strong>{f.severity} · {f.category}</strong>
            <p className="mono">{f.file}{f.line ? `:${f.line}` : ""}: {f.title}</p>
            <p className="sub">{f.explanation}</p>
            {f.suggestion && <div className="code">{f.suggestion}</div>}
          </div>
        ))
      )}
    </>
  );
}

function CITab({ t }: { t: PRTrace }) {
  const wf = t.ci_detail?.workflows ?? [];
  return (
    <>
      <h3>{CI_LABEL[t.ci]}</h3>
      <p className="sub">Commit {short(t.head_sha)}</p>
      <div className="code">
        {wf.length === 0
          ? "No workflow runs recorded for this commit."
          : wf.map((w) => `${w.workflow}  ${w.conclusion ?? w.status ?? "unknown"}  (run ${w.run_id}, attempt ${w.attempt})`).join("\n")}
      </div>
      {t.triage_detail.map((tr, i) => (
        <div className="actionbox finding" key={i}>
          <strong>CI Triage · {tr.result.category} · {Math.round(tr.result.confidence * 100)}%</strong>
          <p className="mono">{tr.result.failing_job}{tr.result.failing_step ? ` › ${tr.result.failing_step}` : ""}</p>
          <p className="sub">{tr.result.root_cause}</p>
          {(tr.result.evidence ?? []).length > 0 && <div className="code">{(tr.result.evidence ?? []).join("\n")}</div>}
          {tr.result.suggested_fix && <p className="sub">Suggested fix: {tr.result.suggested_fix}</p>}
        </div>
      ))}
    </>
  );
}

function PolicyTab({ t }: { t: PRTrace }) {
  if (t.decisions.length === 0) return <p className="sub">No policy decisions yet.</p>;
  return (
    <>
      <h3>{t.rule_id ?? "No merge decision for this commit"}</h3>
      <p>{t.reasons.join(" ")}</p>
      <div className="code">
        {t.decisions
          .map((d) => `${clock(d.created_at)}  ${d.action}  ${d.outcome}  ${d.rule_id}  ${short(d.head_sha)}`)
          .join("\n")}
      </div>
    </>
  );
}

/** Every model call for this PR, oldest first. The structured output is stored on the last call of
 * each agent run; it was masked by the server and is shown as text only. */
function AgentRuns({ runs }: { runs: AgentRun[] }) {
  return (
    <section className="card block">
      <div className="cardhead">
        <div>
          <h2>Agent runs</h2>
          <div className="sub">The structured output each agent returned, after code checked it. Secrets are masked.</div>
        </div>
        <span className="pill">{runs.length} {runs.length === 1 ? "call" : "calls"}</span>
      </div>
      {runs.length === 0 ? (
        <div className="empty">No agent runs recorded for this pull request.</div>
      ) : (
        runs.map((r) => (
          <details className="agentrun" key={r.id}>
            <summary>
              <strong>{ROLE_LABEL[r.role] ?? r.role}</strong>
              <span className="sub mono">
                {r.model} · {short(r.head_sha)} · {(r.latency_ms / 1000).toFixed(1)}s
                {r.total_tokens != null ? ` · ${r.total_tokens.toLocaleString()} tokens` : ""}
                {r.tool_calls?.length ? ` · ${r.tool_calls.length} tool ${r.tool_calls.length === 1 ? "call" : "calls"}` : ""}
                {" · "}{clock(r.created_at)}
              </span>
              {r.error && <StatusPill value="error" />}
            </summary>
            {r.error && <p className="form-error">{r.error}</p>}
            {r.output ? (
              <pre className="code">{JSON.stringify(r.output, null, 2)}</pre>
            ) : (
              <p className="sub">
                No output stored for this call: it was an earlier step of the run, or it was recorded before outputs were kept.
              </p>
            )}
          </details>
        ))
      )}
    </section>
  );
}

export default function PRDetailPage() {
  const params = useParams<{ number: string }>();
  const number = Number(params.number);
  const me = useSession();
  const repo = useRepoLabel();
  const dry = me.mode === "dry_run";
  const [t, setT] = useState<PRTrace | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [tab, setTab] = useState<Tab>("Trace");
  const [confirm, setConfirm] = useState<"approve" | "reject" | null>(null);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [toast, setToast] = useState<string | null>(null);
  const clearToast = useCallback(() => setToast(null), []);
  const closeModal = useCallback(() => { if (!busy) setConfirm(null); }, [busy]);

  const load = useCallback(() => {
    if (!Number.isInteger(number) || number <= 0) {
      setError(new Error("not a pull request number"));
      return;
    }
    api.pr(number).then(setT, setError);
  }, [number]);

  useEffect(load, [load]);

  if (error) {
    return (
      <>
        <Link className="btnlink" href="/prs">← Pull requests</Link>
        {error instanceof ApiError && error.status === 404
          ? <div className="empty">Shipyard has no record of PR #{params.number}.</div>
          : <ErrorNote error={error} />}
      </>
    );
  }
  if (!t) return <Loading />;

  const pending: Approval | undefined = t.approvals.find((a) => a.state === "pending" && a.head_sha === t.head_sha);
  const lines = (t.additions ?? 0) + (t.deletions ?? 0);

  async function act(kind: "approve" | "reject", approval: Approval) {
    if (kind === "reject" && !reason.trim()) {
      setFormError("Give a reason for the rejection.");
      return;
    }
    setBusy(true);
    setFormError(null);
    try {
      const outcome = kind === "approve" ? await api.approve(approval.id) : await api.reject(approval.id, reason.trim());
      setConfirm(null);
      setReason("");
      setToast(outcomeMessage(t!.number, outcome));
      load();
      me.refreshCount();
    } catch (err) {
      setFormError(
        err instanceof ApiError && err.status === 409
          ? "Shipyard is handling an event right now. Nothing was done. Try again in a moment."
          : err instanceof Error ? err.message : String(err),
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <Link className="btnlink" href="/prs">← Pull requests</Link>
      <Hero
        eyebrow={repo}
        title={`#${t.number} ${t.title ?? "Untitled"}`}
        desc={
          <>
            <span className="mono">{t.head_ref ?? "?"} → {t.base_ref ?? me.default_branch}</span>
            {t.author && <> · {t.author}</>} · <span className="mono">{short(t.head_sha)}</span>
            {t.html_url && <> · <a className="btnlink" href={t.html_url} target="_blank" rel="noopener noreferrer">GitHub ↗</a></>}
          </>
        }
        action={<StatusPill value={t.status} />}
      />
      <div className="detailgrid">
        <div className="mini"><span className="sub">CI status</span><strong><StatusText value={t.ci}>{CI_LABEL[t.ci]}</StatusText></strong></div>
        <div className="mini"><span className="sub">Review verdict</span><strong>{t.review ? <StatusText value={t.review}>{REVIEW_LABEL[t.review] ?? t.review}</StatusText> : "Not reviewed"}</strong></div>
        <div className="mini">
          <span className="sub">Changed files</span>
          <strong>{t.changed_files ?? "—"} {t.changed_files === 1 ? "file" : "files"} · {t.additions == null ? "—" : lines} lines</strong>
        </div>
      </div>
      <div className="split block">
        <section className="card">
          <h2>Pull request trace</h2>
          <div className="tabs" role="tablist">
            {TABS.map((name) => (
              <button key={name} type="button" role="tab" aria-selected={tab === name}
                      className={tab === name ? "active" : undefined} onClick={() => setTab(name)}>
                {name}
              </button>
            ))}
          </div>
          {tab === "Trace" && <TraceTab t={t} />}
          {tab === "Review" && <ReviewTab t={t} />}
          {tab === "CI" && <CITab t={t} />}
          {tab === "Policy" && <PolicyTab t={t} />}
        </section>
        <aside className="card">
          <h2>Merge decision</h2>
          <p className="sub mono">{t.rule_id ?? "No decision yet"}</p>
          <StatusPill value={t.status} />
          <p>{t.reasons.join(" ") || "Shipyard has not decided on this commit yet."}</p>
          <div className="smallrow"><span>Head SHA</span><strong className="mono">{short(t.head_sha)}</strong></div>
          <div className="smallrow"><span>Policy source</span><strong>{me.default_branch}</strong></div>
          <div className="smallrow"><span>Mode</span><strong>{dry ? "Dry run" : "Live"}</strong></div>
          <div className="smallrow"><span>Prompt injection</span><strong>{t.injection_suspected ? "Suspected" : "Not detected"}</strong></div>
          <div className="smallrow"><span>Protected path</span><strong>{t.protected_path ? "Yes" : "No"}</strong></div>
          {pending ? (
            <div className="actionbox">
              <h3>Human approval required</h3>
              <p className="sub">
                Approve commit {short(pending.head_sha)} only. Shipyard rechecks the head SHA, CI and policy first.
                A blocking rule still refuses the merge.
                {dry && " Dry run: nothing will be merged on GitHub."}
              </p>
              <div className="right">
                <button className="primary" type="button" onClick={() => { setFormError(null); setConfirm("approve"); }}>
                  {dry ? "Approve (dry run)" : "Approve & merge"}
                </button>
                <button type="button" onClick={() => { setFormError(null); setConfirm("reject"); }}>Reject</button>
              </div>
            </div>
          ) : (
            <p className="sub">No approval action available for this decision.</p>
          )}
        </aside>
      </div>

      <AgentRuns runs={t.agent_runs ?? []} />

      {confirm && pending && (
        <Modal title={confirm === "approve" ? (dry ? "Approve (dry run)?" : "Approve and merge?") : "Reject merge?"} onClose={closeModal}>
          <p>{t.title ?? "Untitled"} · #{t.number}</p>
          <p className="sub">
            Reviewed commit: <span className="mono">{short(pending.head_sha)}</span>. You are signed in as {me.user}.
          </p>
          {confirm === "approve" && (
            <p className="warn">
              {dry
                ? "Dry run: Shipyard records your approval and what it would do. It does not merge on GitHub."
                : "Live: if the recheck passes, Shipyard merges this pull request on GitHub."}
            </p>
          )}
          {confirm === "reject" && (
            <>
              <label htmlFor="reason">Rejection reason</label>
              <textarea id="reason" placeholder="Why should this PR not merge?" value={reason}
                        onChange={(e) => setReason(e.target.value)} autoFocus maxLength={2000} />
            </>
          )}
          {formError && <p className="form-error" role="alert">{formError}</p>}
          <div className="right" style={{ justifyContent: "end", marginTop: 16 }}>
            <button type="button" onClick={closeModal} disabled={busy}>Cancel</button>
            <button className="primary" type="button" disabled={busy} onClick={() => act(confirm, pending)}>
              {busy ? "Working…" : confirm === "approve" ? "Confirm approval" : "Confirm rejection"}
            </button>
          </div>
        </Modal>
      )}
      <Toast message={toast} onDone={clearToast} />
    </>
  );
}
