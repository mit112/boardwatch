import type { ReviewReason } from "../api/types";
import { REASON_PLAIN } from "./jobStatus";

/*
 * The WORDS for each review reason.
 *
 * ONE catalog: the label a filter and a group heading print is `REASON_PLAIN[r].next`, so one reason
 * cannot read two ways. Copy that enumerates a
 * closed catalog by hand goes stale the first time the catalog grows. `REASON_PLAIN` is a
 * `Record<ReviewReason, ...>`, so a member added server-side is a compile error there.
 */
export const REVIEW_REASON_LABELS: Record<ReviewReason, string> = Object.fromEntries(
  (Object.keys(REASON_PLAIN) as ReviewReason[]).map((reason) => [reason, REASON_PLAIN[reason].next]),
) as Record<ReviewReason, string>;
