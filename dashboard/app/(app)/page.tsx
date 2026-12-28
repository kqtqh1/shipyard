"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { PRTable } from "@/components/prtable";
import { useRepoLabel, useSession } from "@/components/session";
import { ErrorNote, Flow, Hero, Loading, Pill, Stat } from "@/components/ui";
import { api, short, type Overview } from "@/lib/api";
import { ROLE_LABEL } from "@/lib/format";


export default function OverviewPage() {
  const me = useSession();
  const repo = useRepoLabel();
  const [data, setData] = useState<Overview | null>(null);
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    api.overview().then(setData, setError);
  }, []);

  return (
    <>
      <Hero
        eyebrow={repo}
        title="Control center."
        desc="Monitor reviews, CI health and every decision before code ships."
        action={<span className="repo">◉ &nbsp; {me.repo.split("/")[1]} / {me.default_branch}</span>}
      />
      {error ? <ErrorNote error={error} /> : !data ? <Loading /> : (
        <>
          <div className="statgrid">
            <Stat label="Pull requests" value={data.counts.pull_requests} desc="Recorded by Shipyard" />
            <Stat label="Awaiting approval" value={data.counts.awaiting_approval} desc="Human decision required" />
            <Stat label="CI failures" value={data.counts.ci_failures} desc="Failed on the current head" />
            <Stat label="Blocked merges" value={data.counts.blocked} desc="Policy-protected changes" />
          </div>
          <div className="grid">
            <section className="card flowcard">
              <div className="cardhead">
                <div>
                  <h2>Agent workflow</h2>
                  <div className="sub">Event → decision → action</div>
                </div>
                <Pill>Read-only agents</Pill>
              </div>
              <Flow />
              <div className="flowfoot">
                <span>Commit-scoped state · SQLite</span>
                <span>Policy source: {me.default_branch}</span>
              </div>
            </section>
            <section className="card">
              <div className="cardhead">
                <div>
                  <h2>Needs your attention</h2>
                  <div className="sub">Open the trace to make a decision.</div>
                </div>
                <Link className="btnlink" href="/approvals">Queue →</Link>
              </div>
              {data.pending.length === 0 ? (
                <div className="empty">No pending approvals.</div>
              ) : (
                data.pending.slice(0, 3).map((a) => (
                  <div className="actionbox" key={a.id}>
                    <span className="mono">#{a.pr} · {short(a.head_sha)}</span>
                    <h3>{a.title ?? "Untitled"}</h3>
                    <p className="sub">{a.reasons[0] ?? "Human approval required."}</p>
                    <div className="pillrow">
                      {a.rule_id && <Pill>{a.rule_id}</Pill>}
                    </div>
                    <Link className="primary btn-block" href={`/prs/${a.pr}`}>Review approval →</Link>
                  </div>
                ))
              )}
              <div className="cardhead" style={{ marginTop: 24, marginBottom: 9 }}>
                <div>
                  <h2>Agent activity</h2>
                  <div className="sub">Latest recorded runs</div>
                </div>
              </div>
              {data.agent_runs.length === 0 ? (
                <div className="empty">No agent runs yet.</div>
              ) : (
                data.agent_runs.map((r) => (
                  <div className="smallrow" key={r.id}>
                    <div>
                      <strong>{ROLE_LABEL[r.role] ?? r.role}</strong>
                      <span className="sub">
                        {r.error ? "failed" : r.model} · #{r.pr}
                        {r.total_tokens ? ` · ${r.total_tokens.toLocaleString()} tokens` : ""}
                      </span>
                    </div>
                    <span className="mono">{(r.latency_ms / 1000).toFixed(1)}s</span>
                  </div>
                ))
              )}
            </section>
          </div>
          <section className="card block">
            <div className="cardhead">
              <div>
                <h2>Recent pull requests</h2>
                <div className="sub">Latest review outcomes</div>
              </div>
              <Link className="btnlink" href="/prs">All pull requests →</Link>
            </div>
            <PRTable items={data.recent} emptyText="No pull requests recorded yet." />
          </section>
        </>
      )}
    </>
  );
}
