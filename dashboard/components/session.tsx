"use client";

import { createContext, useContext } from "react";
import type { Me } from "@/lib/api";

export interface Session extends Me {
  /** Re-read the pending-approval count in the nav (after an approve or reject). */
  refreshCount: () => void;
}

export const SessionContext = createContext<Session | null>(null);

export function useSession(): Session {
  const me = useContext(SessionContext);
  if (!me) throw new Error("useSession outside the signed-in shell");
  return me;
}

/** "owner / repo" for the page eyebrow. */
export function useRepoLabel(): string {
  const me = useSession();
  return me.repo.replace("/", " / ");
}
