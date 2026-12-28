"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { useRepoLabel, useSession } from "@/components/session";
import { ErrorNote, Hero, Loading, Pill, StatusPill } from "@/components/ui";
import { ago, api, short, type Approval } from "@/lib/api";

const STATE_LABEL: Record<Approval["state"], string> = {
  pending: "Pending",
  approved: "Approved",
  executed: "Merged",
  rejected: "Rejected",
  stale: "Stale",
  refused: "Refused",
  failed: "Failed",
  withdrawn: "Withdrawn",
};

function resolvedLine(a: Approval, dry: boolean): string {
  const who = a.decided_by ? `by ${a.decided_by}` : "by Shipyard";
  const when = ago(a.decided_at ?? a.created_at);
  if (a.state === "executed") return `${dry ? "Approved (dry run, not merged)" : "Approved and merged"} ${who} · ${when}`;
  if (a.state === "rejected") return `Rejected ${who}: ${a.decision_reason ?? ""} · ${when}`;
  if (a.state === "refused") return `Approval refused on recheck: ${a.decision_reason ?? ""} · ${when}`;
  if (a.state === "stale") return `New commit pushed; approval no longer valid · ${when}`;
  if (a.state === "withdrawn") return `Withdrawn: ${a.decision_reason || "a new decision replaced it"} · ${when}`;
  return `${STATE_LABEL[a.state]} ${who} · ${when}`;
}

export default function ApprovalsPage() {
  const me = useSession();
  const repo = useRepoLabel();
  const dry = me.mode === "dry_run";
  const [data, setData] = useState<{ pending: Approval[]; resolved: Approval[] } | null>(null);
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    api.approvals().then(setData, setError);
  }, []);

  return (
    <>
      <Hero
        eyebrow={repo}
        title="Approval queue."
        desc="Only changes that policy sends for approval appear here. Approval never overrides a blocking rule."
        action={data ? <Pill tone={data.pending.length ? "warn" : undefined}>{data.pending.length} pending</Pill> : undefined}
      />
      {error ? <ErrorNote error={error} /> : !data ? <Loading /> : (
        <>
          <section className="card">
            <div className="cardhead">
              <div>
                <h2>Awaiting human approval</h2>
                <div className="sub">
                  The executor rechecks the commit SHA, CI and policy before merging.
                  {dry && " Dry run: an approval is recorded, but nothing is merged on GitHub."}
                </div>
              </div>
            </div>
            {data.pending.length === 0 ? (
              <div className="empty">You are all caught up.</div>
            ) : (
              data.pending.map((a) => (
                <div className="smallrow" key={a.id}>
                  <div>
                    <span className="mono">#{a.pr} · {short(a.head_sha)}</span>
                    <h2>{a.title ?? "Untitled"}</h2>
                    <span className="sub">{a.reasons.join(" ")}</span>
                    <div className="pillrow">
                      {a.rule_id && <Pill>{a.rule_id}</Pill>}
                      <Pill>Queued {ago(a.created_at)}</Pill>
                    </div>
                  </div>
                  <Link className="primary btn" href={`/prs/${a.pr}`}>Inspect →</Link>
                </div>
              ))
            )}
          </section>
          <section className="card block">
            <h2>Resolved approvals</h2>
            {data.resolved.length === 0 ? (
              <div className="empty">No resolved approvals yet.</div>
            ) : (
              data.resolved.map((a) => (
                <div className="smallrow" key={a.id}>
                  <div>
                    <strong>
                      <Link className="prlink" href={`/prs/${a.pr}`}>#{a.pr} · {a.title ?? "Untitled"}</Link>
                    </strong>
                    <span className="sub">{resolvedLine(a, dry)}</span>
                  </div>
                  <StatusPill value={a.state}>{a.state === "executed" && dry ? "Would merge" : STATE_LABEL[a.state]}</StatusPill>
                </div>
              ))
            )}
          </section>
        </>
      )}
    </>
  );
}
