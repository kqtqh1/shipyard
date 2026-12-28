"use client";

import { useRouter } from "next/navigation";
import { Empty, StatusPill, StatusText } from "@/components/ui";
import { CI_LABEL, REVIEW_LABEL, ago, type PRSummary } from "@/lib/api";

export function PRTable({ items, emptyText = "No pull requests match your filters." }: { items: PRSummary[]; emptyText?: string }) {
  const router = useRouter();
  const open = (n: number) => router.push(`/prs/${n}`);
  return (
    <div className="tablewrap">
      <table>
        <thead>
          <tr>
            <th>Pull request</th>
            <th>CI status</th>
            <th>Review</th>
            <th>Policy / result</th>
            <th>Updated</th>
            <th aria-label="Open" />
          </tr>
        </thead>
        <tbody>
          {items.map((x) => (
            <tr
              key={x.number}
              className="clickable"
              tabIndex={0}
              onClick={() => open(x.number)}
              onKeyDown={(e) => e.key === "Enter" && open(x.number)}
            >
              <td>
                <span className="num">#{x.number}</span>&nbsp; <strong>{x.title ?? "Untitled"}</strong>
                <div className="sub mono">{x.head_ref ?? "—"}</div>
              </td>
              <td>
                <StatusPill value={x.ci}>{CI_LABEL[x.ci]}</StatusPill>
              </td>
              <td>{x.review ? <StatusText value={x.review}>{REVIEW_LABEL[x.review] ?? x.review}</StatusText> : "Not reviewed"}</td>
              <td>
                <StatusPill value={x.status} />
              </td>
              <td className="sub">{ago(x.updated_at)}</td>
              <td aria-hidden="true">↗</td>
            </tr>
          ))}
        </tbody>
      </table>
      {items.length === 0 && <Empty>{emptyText}</Empty>}
    </div>
  );
}
