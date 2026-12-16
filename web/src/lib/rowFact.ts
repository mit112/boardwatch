import type { QueueRow } from "../api/types";
import type { RowFact } from "../components/desk/contracts";
import { todayIso } from "./format";

/*
 * The ONE thing that sets a row apart, or nothing. In this order: a confirmed blocker, the years
 * the job asks for, an application at the same employer, a follow-up, a missing résumé.
 *
 * "Reads senior" is never produced: in the senior list it is true of every row, so it sets none
 * apart.
 *
 * A fact whose text (digits ignored) would show on more than a third of the rows given is dropped
 * for all of them: a fact true of most of the list tells the reader nothing about one job. The
 * years fact counts WITH its digits, because the number is what tells rows apart: "Asks 5+ years"
 * on more than a third of the rows is dropped for those rows, while "Asks 8+ years" on a tenth is
 * kept.
 */

const DAY_MS = 86_400_000;
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

function blockerOf(row: QueueRow): string | null {
  // Each is 24 characters or fewer: a blocker names itself, it does not explain itself.
  if (row.status === "closed") return "Job closed";
  if (row.verdict === "ineligible") return "Requirement not met";
  if (row.judge_verdict === "ineligible") return "Review found a blocker";
  return null;
}

function appliedHere(row: QueueRow, now: number): string | null {
  const latest = (row.company_recent_applications ?? [])[0];
  if (latest === undefined) return null;
  const at = Date.parse(latest.applied_at);
  if (Number.isNaN(at)) return null;
  const days = Math.max(0, Math.floor((now - at) / DAY_MS));
  if (days === 0) return "Applied here today";
  return `Applied here ${String(days)} ${days === 1 ? "day" : "days"} ago`;
}

function followUp(row: QueueRow): string | null {
  const date = row.follow_up;
  if (date == null) return null;
  if (date === todayIso()) return "Follow up today";
  const [, month, day] = date.split("-");
  const name = MONTHS[Number(month) - 1];
  if (name === undefined || day === undefined) return null;
  return `Follow up ${name} ${String(Number(day))}`;
}

/** Facts a row could show, best first. A follow-up that is not yet due is still a fact. */
function candidates(row: QueueRow, now: number): RowFact[] {
  const out: RowFact[] = [];
  const blocker = blockerOf(row);
  if (blocker !== null) out.push({ text: blocker, tone: "blocker" });
  const asked = row.years_asked;
  if (asked != null && asked >= 1) out.push({ text: `Asks ${String(asked)}+ years`, tone: "plain" });
  const applied = appliedHere(row, now);
  if (applied !== null) out.push({ text: applied, tone: "plain" });
  const follow = followUp(row);
  if (follow !== null) out.push({ text: follow, tone: "plain" });
  if (row.pdf_available !== true) out.push({ text: "No résumé", tone: "plain" });
  return out;
}

const shape = (text: string): string => text.replace(/\d+/g, "#");
const yearsFact = /^Asks \d+\+ years$/;
/** The drop-rule key: the years fact keeps its digits; every other fact ignores them. */
const factKey = (text: string): string => (yearsFact.test(text) ? text : shape(text));

export function factFor(rows: QueueRow[]): (row: QueueRow) => RowFact | null {
  const now = Date.now();
  const all = new Map<number, RowFact[]>();
  const seen = new Map<string, number>();
  for (const row of rows) {
    const facts = candidates(row, now);
    all.set(row.posting_id, facts);
    for (const key of new Set(facts.map((fact) => factKey(fact.text)))) {
      seen.set(key, (seen.get(key) ?? 0) + 1);
    }
  }
  const dropped = new Set<string>();
  for (const [key, count] of seen) if (count * 3 > rows.length) dropped.add(key);
  return (row) => {
    const facts = all.get(row.posting_id) ?? candidates(row, now);
    return facts.find((fact) => !dropped.has(factKey(fact.text))) ?? null;
  };
}

