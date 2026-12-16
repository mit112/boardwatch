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

/** The four lists, then the one entry that is not a list. */
export type AppliedListId = AppliedGroupKey | "numbers";

/** The list to open on: Needs you now if it has rows, else Waiting, else the first with rows. */
export function defaultAppliedList(groups: Record<AppliedGroupKey, readonly unknown[]>): AppliedGroupKey {
  if (groups.needs.length > 0) return "needs";
  if (groups.waiting.length > 0) return "waiting";
  return APPLIED_GROUPS.find((group) => groups[group.key].length > 0)?.key ?? "waiting";
}

/** When the application was made, short: no year in this year, and nothing at all for a bare
 *  "interested" or a missing date, since no date may be invented for them. */
export function shortAppliedDate(row: AppliedRow, now: Date = new Date()): string {
  if (row.status === "interested") return "";
  const stamp = row.submitted_at ?? row.created_at ?? null;
  if (stamp == null) return "";
  const at = new Date(stamp);
  if (Number.isNaN(at.getTime())) return "";
  return at.toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    ...(at.getFullYear() === now.getFullYear() ? {} : { year: "numeric" }),
  });
}

/** Whole days since an ISO timestamp, or null when it is absent or unreadable. */
export function daysSince(iso: string | null | undefined, now: number = Date.now()): number | null {
  if (iso == null) return null;
  const at = Date.parse(iso);
  if (Number.isNaN(at)) return null;
  return Math.max(0, Math.floor((now - at) / 86_400_000));
}

/** Whether a closed job is rare enough in this list to be worth saying. */
export function closedSetsApart(rows: readonly AppliedRow[]): boolean {
  return rows.filter((entry) => entry.posting_status === "closed").length * 3 < rows.length;
}

/**
 * The ONE thing that sets a row apart in its list, or null. A fact most of a list would show is
 * not shown: "Closed" is drawn only while fewer than a third of the list's rows would carry it.
 */
export function appliedFact(
  row: AppliedRow,
  list: AppliedGroupKey,
  /** From `closedSetsApart`, once for the whole list. */
  showClosed: boolean,
): string | null {
  switch (list) {
    case "needs":
      if (isFollowUpDue(row.follow_up)) return "Follow-up due";
      return row.status === "offer" ? "Offer" : row.status === "interviewing" ? "Interviewing" : null;
    case "ended":
      return row.status === "rejected" ? "Rejected by employer" : "Withdrawn";
    case "quiet": {
      const days = daysSince(row.last_activity_at);
      return days === null ? null : `${String(days)} ${days === 1 ? "day" : "days"}`;
    }
    case "waiting": {
      if (row.status === "interested") return "Not applied yet";
      if (row.posting_status !== "closed") return null;
      return showClosed ? "Closed" : null;
    }
  }
}
