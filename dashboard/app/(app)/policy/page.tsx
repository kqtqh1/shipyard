"use client";

import { useEffect, useState } from "react";
import { useRepoLabel } from "@/components/session";
import { ErrorNote, Hero, Loading, Pill, StatusPill } from "@/components/ui";
import { api, type PolicyView } from "@/lib/api";

export default function PolicyPage() {
  const repo = useRepoLabel();
  const [data, setData] = useState<PolicyView | null>(null);
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    api.policy().then(setData, setError);
  }, []);

  const merge = data?.policy?.merge;
  return (
    <>
      <Hero eyebrow={repo} title="Repository policy." desc="Deterministic rules loaded from the default branch." action={<Pill>Read-only</Pill>} />
      {error ? <ErrorNote error={error} /> : !data ? <Loading /> : (
        <>
          {data.problem && (
            <div className="actionbox" role="alert" style={{ marginTop: 0, marginBottom: 14 }}>
              <strong>Policy could not be loaded.</strong>
              <p className="sub">{data.problem} Every merge is refused until this is fixed.</p>
            </div>
          )}
          <div className="split">
            <div className="card">
              <h2>Merge tiers</h2>
              <div className="smallrow">
                <div>
                  <strong>Tier 0 · Auto-merge</strong>
                  <span className="sub">
                    {merge?.auto_merge.enabled
                      ? `Only ${merge.auto_merge.allowed_paths.join(", ") || "no paths"} and at most ${merge.auto_merge.max_changed_lines} lines, CI green and review approved`
                      : "Disabled by policy"}
                  </span>
                </div>
                <StatusPill value="ALLOW" />
              </div>
              <div className="smallrow">
                <div>
                  <strong>Tier 1 · Human approval</strong>
                  <span className="sub">Eligible code changes, and anything over {merge?.large_pr_lines ?? "—"} lines</span>
                </div>
                <StatusPill value="NEEDS_APPROVAL" />
              </div>
              <div className="smallrow">
                <div>
                  <strong>Tier 2 · Never merge</strong>
                  <span className="sub">Protected paths, stale commits, failed checks or injection. Human approval cannot override this.</span>
                </div>
                <StatusPill value="BLOCK" />
              </div>
              <h2 style={{ marginTop: 20 }}>Protected paths</h2>
              <div className="code">{merge?.protected_paths.length ? merge.protected_paths.join("\n") : "None"}</div>
              <h2 style={{ marginTop: 20 }}>Action safeguards</h2>
              <div className="smallrow">
                Flaky-test reruns{" "}
                <strong>
                  {data.policy?.ci_triage
                    ? `Maximum ${data.policy.ci_triage.rerun.max_reruns_per_run}`
                    : "—"}
                </strong>
              </div>
              <div className="smallrow">Approval recheck <strong>SHA, CI and policy</strong></div>
              <div className="smallrow">Secrets <strong>Masked</strong></div>
              <div className="smallrow">GitHub writer <strong>Executor only</strong></div>
            </div>
            <div className="card">
              <h2>Active configuration</h2>
              <p className="sub mono">{data.source}</p>
              <div className="code policy-text">{data.text ?? "No policy file found."}</div>
            </div>
          </div>
          <section className="card block">
            <h2>Rule evaluation order</h2>
            <p className="sub">The first rule that matches decides. Blocking rules come before approval rules.</p>
            <div className="tablewrap">
              <table>
                <thead>
                  <tr><th>Order</th><th>Rule ID</th><th>Condition</th><th>Decision</th></tr>
                </thead>
                <tbody>
                  {data.merge_rules.map((r, i) => (
                    <tr key={r.rule_id}>
                      <td>{i + 1}</td>
                      <td className="mono">{r.rule_id}</td>
                      <td className="wrap">{r.condition}</td>
                      <td><StatusPill value={r.outcome} /></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </>
  );
}
