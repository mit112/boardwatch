import type { QueueRow } from "../api/types";
import { REASON_PLAIN } from "./jobStatus";

/**
 * The one sentence above the job text, or nothing. A real disagreement between the two readings
 * first, then why the job is set aside. Unsure against clear is the usual state and says nothing.
 */
export function jobBanner(row: QueueRow): string | null {
  const readings = [row.verdict, row.judge_verdict ?? null];
  if (readings.includes("eligible") && readings.includes("ineligible")) {
    return "The rules and the second review disagree. Neither one wins.";
  }
  const reason = row.review_reason;
  if (reason == null || !(reason in REASON_PLAIN)) return null;
  const quote = row.form_question ?? row.off_target_reason;
  const sentence = `${REASON_PLAIN[reason].next}.`;
  return quote == null || quote === "" ? sentence : `${sentence} “${quote}”`;
}
