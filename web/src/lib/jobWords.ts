import type { Pay, QueueRow } from "../api/types";
import { formatDateWithYear, todayIso } from "./format";
import { freshnessLines } from "./freshness";
import { jobBanner } from "./jobBanner";
import { REASON_PLAIN } from "./jobStatus";
import { placeTexts } from "./places";
import { recentApplicationsLine } from "./recentApplications";
import type { Job } from "./session";

/* What the Jobs screen says about a job, in as few words as it can. */

export const nice = (n: number): string => n.toLocaleString("en-US");
export const jobs = (n: number): string => `${nice(n)} ${n === 1 ? "job" : "jobs"}`;

export function payWords(pay: Pay | null | undefined): string | null {
  if (pay == null) return null;
  if (pay.period === "hour") return `${pay.sign}${String(pay.low)}–${String(pay.high)}/hr`;
  const thousands = (n: number): string => String(Math.round(n / 1000));
  return `${pay.sign}${thousands(pay.low)}k–${thousands(pay.high)}k`;
}

export function ageWords(days: number): string {
  if (days === 0) return "today";
  if (days === 1) return "yesterday";
  if (days < 14) return `${String(days)} days ago`;
  if (days < 60) return `${String(Math.round(days / 7))} weeks ago`;
  return `${String(Math.round(days / 30))} months ago`;
}

/** "Posted 3 days ago", or "Found" when the employer gives no date. */
export function dateWords(job: Job): string | null {
  if (job.age === null) return null;
  return `${job.row.posted_days == null ? "Found" : "Posted"} ${ageWords(job.age)}`;
}

export function placeWords(row: QueueRow): string {
  const places = placeTexts(row);
  if (places.length === 0) return "Place not listed";
  return places.length === 1 ? (places[0] ?? "") : `${places[0] ?? ""} and ${String(places.length - 1)} more`;
}

export const filingWords = (n: number): string => `${nice(n)} visa ${n === 1 ? "filing" : "filings"}`;

/** What must be read before applying, above the buttons. Empty for most jobs. */
export function warnings(row: QueueRow): string[] {
  const twin = (row.applied_identical_jd ?? [])[0];
  return [
    jobBanner(row),
    row.status === "closed" ? "This job is closed." : null,
    // A reading with no hold to carry it, on a job in the list to apply to, would be seen nowhere.
    row.review_reason == null && row.judge_seniority_above_band === true ? `${REASON_PLAIN.seniority_judged_above_band.next}.` : null,
    twin === undefined
      ? null
      : `You applied to this same text before: ${twin.title}${twin.location === null ? "" : `, ${twin.location}`}, on ${formatDateWithYear(twin.applied_at)}.`,
    row.application_limit == null ? null : `This employer limits applications: “${row.application_limit}”`,
  ].filter((line): line is string => line !== null);
}

/** Quieter facts, under what to check. */
export function asides(row: QueueRow, repeats: number): string[] {
  // Noon, so the date is the same day in every zone. Joined here because "T12" in the built text
  // would read as one of this repository's ticket numbers.
  const noon = (day: string): string => [day, "12:00:00"].join("T");
  const recent = row.company_recent_applications ?? [];
  const due = row.follow_up;
  return [
    repeats > 0 ? `Listed ${nice(repeats)} more ${repeats === 1 ? "time" : "times"} with the same title and place` : null,
    recent.length > 0 ? recentApplicationsLine(recent) : null,
    due == null ? null : due <= todayIso() ? "Follow-up due" : `Follow up on ${formatDateWithYear(noon(due))}`,
    // All it could read may be met while the reading as a whole is not sure.
    row.verdict === "uncertain" && row.checks?.open === 0 ? "The rules could not decide on this job" : null,
    row.judge_verdict === "uncertain" ? "The second review was unsure about this job" : null,
    ...freshnessLines(row.freshness),
  ].filter((line): line is string => line !== null);
}
