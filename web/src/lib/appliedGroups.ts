import type { AppliedRow } from "../api/types";
import { isFollowUpDue } from "./format";

/*
 * The four groups of the Applied page. Derived from the row on every draw and stored nowhere, so a
 * group can never disagree with the status and the follow-up date it is made from.
 *
 * Quiet is the SERVER's reading (`row.quiet`: still applied, nothing logged for 21 days or more).
 * It is the absence of a record and is never called rejected. A due follow-up outranks it: a date
 * the owner pinned is a thing to do today, whatever else is true.
 */
export type AppliedGroupKey = "needs" | "waiting" | "quiet" | "ended";

export const APPLIED_GROUPS: readonly { key: AppliedGroupKey; label: string }[] = [
  { key: "needs", label: "Needs you now" },
  { key: "waiting", label: "Waiting" },
  { key: "quiet", label: "Quiet" },
  { key: "ended", label: "Ended" },
];

export function appliedGroupOf(row: AppliedRow): AppliedGroupKey {
  if (row.status === "rejected" || row.status === "withdrawn") return "ended";
  if (row.status === "interviewing" || row.status === "offer" || isFollowUpDue(row.follow_up)) {
    return "needs";
  }
  return row.quiet === true ? "quiet" : "waiting";
}

/** The rows split by group, each group in the order it arrived. Empty groups are kept (as `[]`). */
export function groupApplied(rows: readonly AppliedRow[]): Record<AppliedGroupKey, AppliedRow[]> {
  const out: Record<AppliedGroupKey, AppliedRow[]> = {
    needs: [],
    waiting: [],
    quiet: [],
    ended: [],
  };
  for (const row of rows) out[appliedGroupOf(row)].push(row);
  return out;
}
