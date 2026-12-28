"use client";

import { useRouter } from "next/navigation";
import { useMemo, useState, type FormEvent } from "react";
import { Brand, ThemeToggle } from "@/components/ui";
import { ApiError, api } from "@/lib/api";

function ContributionGrid() {
  // Same deterministic pattern as the wireframe: decorative only.
  const cells = useMemo(
    () =>
      Array.from({ length: 90 * 23 }, (_, i) => {
        const v = ((i * 73 + Math.floor(i / 90) * 131 + ((i * i) % 101) * 29) % 1000) / 1000;
        const level = v > 0.995 ? 4 : v > 0.98 ? 3 : v > 0.94 ? 2 : v > 0.83 ? 1 : 0;
        return { level, delay: `${-i % 19}s` };
      }),
    [],
  );
  return (
    <div className="contribution-grid" aria-hidden="true">
      {cells.map((c, i) => (
        <i key={i} data-level={c.level} style={{ ["--delay" as string]: c.delay }} />
      ))}
    </div>
  );
}

export default function LoginPage() {
  const router = useRouter();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.login(username, password);
      setPassword("");
      router.replace("/");
    } catch (err) {
      setPassword("");
      setError(
        err instanceof ApiError && err.status === 429
          ? "Too many failed attempts. Wait a minute and try again."
          : err instanceof ApiError && err.status === 503
            ? "No dashboard users are configured on the server."
            : err instanceof ApiError && err.status === 401
              ? "Wrong user name or password."
              : "Could not reach Shipyard.",
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="login">
      <ContributionGrid />
      <header className="login-header">
        <Brand />
        <div className="right">
          <ThemeToggle />
        </div>
      </header>
      <main className="login-stage">
        <div className="login-body">
          <section className="login-intro">
            <h1>
              Move code. <span>Not risk.</span>
            </h1>
            <p>
              Shipyard is a multi-agent GitHub automation platform. Review pull requests, diagnose failed
              CI pipelines, and safely ship code with policy-enforced approvals.
            </p>
            <div className="login-features">
              <span>CI / CD triage</span>
              <span>AI code review</span>
              <span>Human approval</span>
            </div>
          </section>
          <div className="login-form-wrap">
            <form className="loginform" onSubmit={submit}>
              <h2>Sign in</h2>
              <p className="sub">Access your DevOps workspace.</p>
              <label htmlFor="username">User name</label>
              <input
                id="username"
                autoComplete="username"
                placeholder="your-name"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                required
              />
              <label htmlFor="pass">Password</label>
              <input
                id="pass"
                type="password"
                autoComplete="current-password"
                placeholder="Enter password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                required
              />
              {error && (
                <p className="form-error" role="alert">
                  {error}
                </p>
              )}
              <button className="primary" disabled={busy}>
                {busy ? "Signing in…" : "Sign in"} <span aria-hidden="true">→</span>
              </button>
            </form>
          </div>
        </div>
      </main>
      <footer className="login-footer">
        <span>Shipyard / DevOps control center</span>
        <span>Session cookie only · Passwords are never stored</span>
      </footer>
    </div>
  );
}
