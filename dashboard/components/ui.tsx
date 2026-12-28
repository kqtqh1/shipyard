"use client";

import { useEffect, useState, type ReactNode } from "react";
import { toneOf, type Tone } from "@/lib/format";

export function Brand() {
  return (
    <div className="brand">
      <span className="mark" aria-hidden="true">
        <i />
        <i />
        <i />
        <i />
      </span>
      shipyard.
    </div>
  );
}

export function Pill({ children, dark = false, tone }: { children: ReactNode; dark?: boolean; tone?: Tone }) {
  const cls = tone && tone !== "neutral" ? ` tone-${tone}` : dark ? " dark" : "";
  return <span className={`pill${cls}`}>{children}</span>;
}

/** A pill coloured by what it says: green for done/allowed, red for blocked/failed, amber for waiting.
 * `value` is the raw status used for the colour when the label differs (e.g. "success" shown as "Passed"). */
export function StatusPill({ value, children }: { value: string | null | undefined; children?: ReactNode }) {
  return <Pill tone={toneOf(value)}>{children ?? value}</Pill>;
}

/** Status text in its tone colour (for table cells and mini cards). */
export function StatusText({ value, children }: { value: string | null | undefined; children?: ReactNode }) {
  const tone = toneOf(value);
  return <span className={tone === "neutral" ? undefined : `tone-text-${tone}`}>{children ?? value}</span>;
}

export function Hero({ eyebrow, title, desc, action }: { eyebrow: string; title: string; desc: ReactNode; action?: ReactNode }) {
  return (
    <div className="hero">
      <div>
        <div className="eyebrow">{eyebrow}</div>
        <h1>{title}</h1>
        <div className="sub">{desc}</div>
      </div>
      {action}
    </div>
  );
}

export function Stat({ label, value, desc }: { label: string; value: ReactNode; desc: string }) {
  return (
    <div className="card stat">
      <div className="metric">{label}</div>
      <strong>{value}</strong>
      <span>{desc}</span>
    </div>
  );
}

export function Flow() {
  return (
    <div className="flow">
      <div className="node">GitHub webhook<small>Verified delivery</small></div>
      <div className="vert" />
      <div className="node black">LangGraph supervisor<small>Route by event type</small></div>
      <div className="branch" />
      <div className="agents">
        <div className="node">CI Triage<small>Analyze failure</small></div>
        <div className="node">PR Review<small>Inspect changes</small></div>
      </div>
      <div className="branch bottom" />
      <div className="node">Policy engine<small>Allow · Approval · Block</small></div>
      <div className="vert" />
      <div className="node black">Action executor<small>Only GitHub writer</small></div>
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}

export function Loading() {
  return <div className="empty" role="status">Loading…</div>;
}

export function ErrorNote({ error }: { error: unknown }) {
  const message = error instanceof Error ? error.message : String(error);
  return <div className="empty" role="alert">Could not load: {message}</div>;
}

// -- theme -----------------------------------------------------------------------------------------

type Theme = "dark" | "light";

function currentTheme(): Theme {
  if (typeof document === "undefined") return "dark";
  return document.documentElement.dataset.theme === "light" ? "light" : "dark";
}

export function ThemeToggle() {
  const [theme, setTheme] = useState<Theme>("dark");
  useEffect(() => setTheme(currentTheme()), []);
  const next: Theme = theme === "dark" ? "light" : "dark";
  const label = next === "light" ? "Light mode" : "Dark mode";
  return (
    <button
      className="theme-toggle"
      type="button"
      aria-label={`Switch to ${label.toLowerCase()}`}
      title={`Switch to ${label.toLowerCase()}`}
      onClick={() => {
        document.documentElement.dataset.theme = next;
        try {
          localStorage.setItem("shipyard-theme", next);
        } catch {
          /* private mode */
        }
        setTheme(next);
      }}
    >
      <span className="theme-symbol" aria-hidden="true">{theme === "dark" ? "☀" : "☾"}</span>
    </button>
  );
}

// -- toast and modal --------------------------------------------------------------------------------

export function Toast({ message, onDone }: { message: string | null; onDone: () => void }) {
  useEffect(() => {
    if (!message) return;
    const timer = setTimeout(onDone, 4000);
    return () => clearTimeout(timer);
  }, [message, onDone]);
  if (!message) return null;
  return (
    <div className="toast" role="status">
      {message}
    </div>
  );
}

export function Modal({ title, children, onClose }: { title: string; children: ReactNode; onClose: () => void }) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className="modal" role="dialog" aria-modal="true" aria-labelledby="modalTitle" onClick={onClose}>
      <div className="card" onClick={(e) => e.stopPropagation()}>
        <h2 id="modalTitle">{title}</h2>
        {children}
      </div>
    </div>
  );
}
