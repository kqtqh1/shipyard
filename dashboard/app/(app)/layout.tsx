"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { SessionContext } from "@/components/session";
import { Brand, Loading, ThemeToggle } from "@/components/ui";
import { ApiError, api, setSignedOutHandler, type Me } from "@/lib/api";

const NAV = [
  { href: "/", label: "Overview" },
  { href: "/prs", label: "Pull requests" },
  { href: "/approvals", label: "Approvals" },
  { href: "/activity", label: "Activity" },
  { href: "/policy", label: "Policy" },
];

export default function AppShell({ children }: { children: ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const [me, setMe] = useState<Me | null>(null);
  const [pending, setPending] = useState<number>(0);
  const [failed, setFailed] = useState<string | null>(null);

  const refreshCount = useCallback(() => {
    api.approvals().then((a) => setPending(a.pending.length)).catch(() => undefined);
  }, []);

  useEffect(() => {
    setSignedOutHandler(() => router.replace("/login"));
    return () => setSignedOutHandler(null);
  }, [router]);

  useEffect(() => {
    api
      .me()
      .then((m) => {
        setMe(m);
        refreshCount();
      })
      .catch((err) => {
        if (err instanceof ApiError && err.status === 401) router.replace("/login");
        else setFailed(err instanceof Error ? err.message : String(err));
      });
  }, [router, refreshCount]);

  useEffect(() => {
    if (me) refreshCount();
  }, [pathname, me, refreshCount]);

  async function signOut() {
    await api.logout().catch(() => undefined);
    router.replace("/login");
  }

  const session = useMemo(() => (me ? { ...me, refreshCount } : null), [me, refreshCount]);

  if (failed) return <div className="shell"><div className="empty" role="alert">Could not reach Shipyard: {failed}</div></div>;
  if (!me || !session) return <div className="shell"><Loading /></div>;

  const active = (href: string) => (href === "/" ? pathname === "/" : pathname.startsWith(href));
  const live = me.mode === "live";

  return (
    <SessionContext.Provider value={session}>
      <div className="shell">
        <header className="top">
          <Brand />
          <nav className="nav" aria-label="Main navigation">
            {NAV.map((n) => (
              <Link key={n.href} href={n.href} className={active(n.href) ? "active" : undefined}
                    aria-current={active(n.href) ? "page" : undefined}>
                {n.label}
                {n.href === "/approvals" && pending > 0 ? ` (${pending})` : ""}
              </Link>
            ))}
          </nav>
          <div className="right">
            <span className="statusline" title={live ? "Approvals merge on GitHub" : "Writes are logged, not sent"}>
              <span className="dot" /> {live ? "Live" : "Dry run"} · {me.repo}
            </span>
            <ThemeToggle />
            <button className="avatar" title={`Signed in as ${me.user}. Sign out`} aria-label="Sign out" onClick={signOut}>
              {me.user.slice(0, 1).toUpperCase()}
            </button>
          </div>
        </header>
        <main>{children}</main>
        <footer className="footer">
          <span>Shipyard · GitHub automation</span>
          <span>
            Signed in as {me.user} · {live ? "live mode" : "dry run: GitHub writes are logged, not sent"}
          </span>
        </footer>
      </div>
    </SessionContext.Provider>
  );
}
