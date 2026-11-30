import type { RunStatusDoc, RunStatusResponse } from "../api/types";

/*
 * T287: what the run-status file says, as the panel shows it. A run that says `running` but whose
 * process is gone was killed before it could say it ended; that is the case worth a warning, not
 * a progress bar that never moves.
 */

export type RunStatusView =
  | { kind: "none" }
  | { kind: "unreadable"; reason: string }
  | { kind: "running"; status: RunStatusDoc }
  | { kind: "stopped"; status: RunStatusDoc }
  | { kind: "ended"; status: RunStatusDoc };

export function runStatusView(response: RunStatusResponse): RunStatusView {
  const doc = response.run_status;
  if (doc === null) return { kind: "none" };
  if ("unreadable" in doc) return { kind: "unreadable", reason: doc.unreadable };
  if (doc.state !== "running") return { kind: "ended", status: doc };
  return doc.alive ? { kind: "running", status: doc } : { kind: "stopped", status: doc };
}

/** "1 h 12 min", "4 min", "35 s": a run's stages run from seconds to hours. */
export function formatSpan(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${String(s)} s`;
  const minutes = Math.round(s / 60);
  if (minutes < 60) return `${String(minutes)} min`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest === 0 ? `${String(hours)} h` : `${String(hours)} h ${String(rest)} min`;
}

/** Seconds from an ISO instant to `now`, or null when the instant cannot be read. */
export function secondsSince(iso: string | null, now: Date): number | null {
  if (iso === null) return null;
  const at = new Date(iso).getTime();
  return Number.isNaN(at) ? null : (now.getTime() - at) / 1000;
}
