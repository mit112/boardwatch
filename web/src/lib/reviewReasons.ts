import type { QueueRow, ReviewReason } from "../api/types";
import { REASON_PLAIN } from "./jobStatus";

/*
 * The WORDS for each review reason, and the counting the page's copy is generated from.
 *
 * ONE catalog: the label a chip, a group heading and the lane summary print is `REASON_PLAIN[r].next`,
 * the same line a list row prints, so one reason cannot read three ways. Copy that enumerates a
 * closed catalog by hand goes stale the first time the catalog grows. `REASON_PLAIN` is a
 * `Record<ReviewReason, ...>`, so a member added server-side is a compile error there.
 */
export const REVIEW_REASON_LABELS: Record<ReviewReason, string> = Object.fromEntries(
  (Object.keys(REASON_PLAIN) as ReviewReason[]).map((reason) => [reason, REASON_PLAIN[reason].next]),
) as Record<ReviewReason, string>;

export interface ReasonCount {
  reason: ReviewReason;
  count: number;
}

/**
 * How many leads each reason holds, largest first — the order the reader needs, because the
 * biggest bucket is the one worth doing something about.
 *
 * A row whose `review_reason` is not in the catalog is NOT counted and NOT given a bucket of its
 * own: the catalog is closed, so an unrecognised code is a mismatch between this bundle and the
 * server it is being served by (D-360), not a tenth reason. The totals below are taken from the
 * row count rather than from these buckets, so such a row still shows up in the figure the reader
 * acts on and the shortfall is visible rather than papered over.
 */
export function countReviewReasons(rows: QueueRow[]): ReasonCount[] {
  const tally = new Map<ReviewReason, number>();
  for (const row of rows) {
    const reason = row.review_reason;
    if (reason == null || !(reason in REVIEW_REASON_LABELS)) continue;
    tally.set(reason, (tally.get(reason) ?? 0) + 1);
  }
  return [...tally]
    .map(([reason, count]) => ({ reason, count }))
    .sort((a, b) => b.count - a.count);
}

/** `"Not evaluated yet (108), Not sure it is your kind of job (41)"`, or `""` when nothing carries a known reason. */
export function reviewBreakdown(rows: QueueRow[]): string {
  return countReviewReasons(rows)
    .map(({ reason, count }) => `${REVIEW_REASON_LABELS[reason]} (${count.toLocaleString()})`)
    .join(", ");
}

/** The lane's one-sentence summary. The total is the ROW COUNT, never the sum of the buckets. */
export function reviewLaneSentence(rows: QueueRow[]): string {
  const total = rows.length.toLocaleString();
  const breakdown = reviewBreakdown(rows);
  return breakdown === "" ? `${total} held for a look.` : `${total} held for a look: ${breakdown}.`;
}
