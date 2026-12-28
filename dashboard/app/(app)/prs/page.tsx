"use client";

import { useEffect, useMemo, useState } from "react";
import { PRTable } from "@/components/prtable";
import { useRepoLabel } from "@/components/session";
import { ErrorNote, Hero, Loading } from "@/components/ui";
import { api, type PRSummary } from "@/lib/api";

const FILTERS: PRSummary["status"][] = ["Needs approval", "Merged", "Would merge", "Blocked", "Rejected", "Allowed", "Waiting", "Closed"];

export default function PullRequestsPage() {
  const repo = useRepoLabel();
  const [items, setItems] = useState<PRSummary[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState("");

  useEffect(() => {
    api.prs().then(setItems, setError);
  }, []);

  const shown = useMemo(() => {
    const q = search.toLowerCase();
    return (items ?? []).filter(
      (x) =>
        (!filter || x.status === filter) &&
        `#${x.number} ${x.title ?? ""} ${x.head_ref ?? ""}`.toLowerCase().includes(q),
    );
  }, [items, search, filter]);

  return (
    <>
      <Hero eyebrow={repo} title="Pull requests." desc="Review results and CI status for each commit." />
      <section className="card">
        <div className="toolbar">
          <input type="search" placeholder="Search PRs..." aria-label="Search pull requests" value={search}
                 onChange={(e) => setSearch(e.target.value)} />
          <select aria-label="Filter decision" value={filter} onChange={(e) => setFilter(e.target.value)}>
            <option value="">All decisions</option>
            {FILTERS.map((s) => <option key={s} value={s}>{s}</option>)}
          </select>
        </div>
        {error ? <ErrorNote error={error} /> : !items ? <Loading /> : <PRTable items={shown} />}
      </section>
    </>
  );
}
