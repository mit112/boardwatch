import type { CompanyRecentApplication } from "../api/types";
import { formatDateWithYear } from "./format";

/*
 * T401. One sentence for the row and the pane, so the two cannot word the same fact differently.
 * Neutral by design (D-731): it states a count, never a warning.
 */
export function recentApplicationsLine(entries: readonly CompanyRecentApplication[]): string {
  const n = entries.length;
  return `Applied to ${String(n)} other ${n === 1 ? "role" : "roles"} here in 30 days`;
}

/** One role in the pane: title, date, and status as the Applied page words it. */
export function recentApplicationEntry(entry: CompanyRecentApplication): string {
  const status = entry.status === "rejected" ? "rejected by employer" : entry.status;
  return `${entry.title} · ${formatDateWithYear(entry.applied_at)} · ${status}`;
}
