import type { Freshness } from "../api/types";
import { formatDateWithYear } from "./format";

/*
 * T402. The freshness cues as sentences, one source for the row and the pane so the two cannot word
 * one fact two ways. Facts about dates only: never a warning word, never a hold (D-745).
 */
export function freshnessLines(freshness: Freshness | undefined): string[] {
  if (freshness === undefined) return [];
  const lines: string[] = [];
  const reset = freshness.employer_date_reset_days;
  if (reset !== null) {
    lines.push(`Employer date reset; first seen ${String(reset)} ${reset === 1 ? "day" : "days"} earlier`);
  }
  const reopened = freshness.reopened;
  if (reopened > 0) {
    lines.push(reopened === 1 ? "Reopened once" : `Reopened ${String(reopened)} times`);
  }
  if (freshness.reposted_after_close !== null) {
    lines.push(`A posting with this title here closed on ${formatDateWithYear(freshness.reposted_after_close)}`);
  }
  return lines;
}
