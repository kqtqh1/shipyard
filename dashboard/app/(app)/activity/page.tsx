"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { useRepoLabel } from "@/components/session";
import { ErrorNote, Hero, Loading, Pill, StatusPill } from "@/components/ui";
import { KIND_LABEL, api, clock, type AuditEntry } from "@/lib/api";
import { compact, detailText, eventText } from "@/lib/format";

const KINDS = ["", "webhook", "agent", "policy", "execution", "human"] as const;
const PAGE = 100;

export default function ActivityPage() {
  const repo = useRepoLabel();
  const [kind, setKind] = useState<string>("");
  const [rows, setRows] = useState<AuditEntry[] | null>(null);
  const [more, setMore] = useState(false);
  const [error, setError] = useState<unknown>(null);

  const [loading, setLoading] = useState(false);
  const latest = useRef(0); // only the newest request may change the page

  const load = useCallback((k: string, before?: number) => {
    const request = ++latest.current;
    setError(null);
    setLoading(true);
    api.activity(k || undefined, before).then(
      (page) => {
        if (request !== latest.current) return;
        setRows((old) => (before && old ? [...old, ...page] : page));
        setMore(page.length >= PAGE);
        setLoading(false);
      },
      (err) => {
        if (request !== latest.current) return;
        setError(err);
        setLoading(false);
      },
    );
  }, []);

  useEffect(() => {
    setRows(null);
    load(kind);
  }, [kind, load]);

  return (
    <>
      <Hero eyebrow={repo} title="Activity log." desc="Audit trail for webhooks, agents, decisions, executions and human actions." />
      <section className="card">
        <div className="toolbar">
          <select aria-label="Filter by type" value={kind} onChange={(e) => setKind(e.target.value)}>
            {KINDS.map((k) => (
              <option key={k} value={k}>{k ? KIND_LABEL[k] : "All events"}</option>
            ))}
          </select>
        </div>
        {error ? <ErrorNote error={error} /> : !rows ? <Loading /> : (
          <div className="tablewrap">
            <table>
              <thead>
                <tr><th>Time</th><th>Type</th><th>Event</th><th>Details</th><th>Outcome</th></tr>
              </thead>
              <tbody>
                {rows.map((e) => (
                  <tr key={e.id}>
                    <td className="mono" title={e.at}>{clock(e.at)}</td>
                    <td><Pill>{KIND_LABEL[e.kind]}</Pill></td>
                    <td>
                      {eventText(e)}
                      {e.pr != null && <> · <Link className="prlink" href={`/prs/${e.pr}`}>#{e.pr}</Link></>}
                    </td>
                    <td className="mono activity-detail" title={detailText(e)}>{compact(detailText(e))}</td>
                    <td>{e.outcome && <StatusPill value={e.outcome} />}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {rows.length === 0 && <div className="empty">No events recorded.</div>}
            {more && (
              <div className="loadmore">
                <button type="button" disabled={loading} onClick={() => load(kind, rows[rows.length - 1]?.id)}>
                  {loading ? "Loading…" : "Load older"}
                </button>
              </div>
            )}
          </div>
        )}
      </section>
    </>
  );
}
