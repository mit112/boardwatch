import type { QueueResponse, QueueRow, ReviewReason } from "../api/types";
import type { JobGroup, JobView, JobViewId } from "../components/desk/contracts";
import { isFollowUpDue } from "./format";

/*
 * The six job lists of the Jobs screen, cut from one queue answer.
 *
 * `next`, `hand`, `senior` and `aside` PARTITION the server's rows + review + manual: a job is in
 * exactly one of them, and nothing is dropped. `auto` and `due` are views ON those four: a job can
 * be in `next` and in `due` at once. The rail therefore shows counts that do not sum to a total,
 * and that is deliberate.
 */

const SENIOR: ReadonlySet<ReviewReason> = new Set<ReviewReason>([
  "seniority_above_band",
  "seniority_judged_above_band",
]);

const LABELS: Record<JobViewId, string> = {
  next: "Next up",
  hand: "Apply by hand",
  auto: "Auto-apply",
  due: "Follow-ups due",
  senior: "Senior roles",
  aside: "Set aside",
};

const GROUP_OF: Record<JobViewId, JobView["group"]> = {
  next: "To apply",
  hand: "To apply",
  auto: "To apply",
  due: "To apply",
  senior: "Kept apart",
  aside: "Kept apart",
};

export function jobViews(queue: QueueResponse): JobView[] {
  const next = queue.rows;
  const hand = queue.manual ?? [];
  const review = queue.review;
  const senior = review.filter((row) => row.review_reason != null && SENIOR.has(row.review_reason));
  const aside = review.filter((row) => row.review_reason == null || !SENIOR.has(row.review_reason));
  const auto = next.filter((row) => row.apply_route === "auto");
  const due = [...next, ...hand, ...review].filter((row) => isFollowUpDue(row.follow_up));
  const rowsOf: Record<JobViewId, QueueRow[]> = { next, hand, auto, due, senior, aside };
  return (["next", "hand", "auto", "due", "senior", "aside"] as const).map((id) => ({
    id,
    label: LABELS[id],
    group: GROUP_OF[id],
    rows: rowsOf[id],
  }));
}

export const NEW_GROUP = "New since the last run";
export const EARLIER_GROUP = "Earlier, best first";

const isNew = (row: QueueRow, newestRun: number | null): boolean =>
  newestRun != null && row.delivered_run_id === newestRun;

/**
 * The rows of a view in the order its groups need: the jobs of the newest run first, then the
 * rest, each in the server's order. Any other view, or no newest run, keeps the server's order.
 */
export function rowsForGroups(view: JobView, newestRun: number | null): QueueRow[] {
  if (view.id !== "next" || newestRun == null) return view.rows;
  return [
    ...view.rows.filter((row) => isNew(row, newestRun)),
    ...view.rows.filter((row) => !isNew(row, newestRun)),
  ];
}

/**
 * Group headings for the list, indexed into `rowsForGroups(view, newestRun)`. Empty groups are
 * left out. `[]` means one unnamed group: only Next up is split, and only when a newest run is
 * known.
 */
export function groupsOf(view: JobView, newestRun: number | null): JobGroup[] {
  if (view.id !== "next" || newestRun == null) return [];
  const fresh = view.rows.filter((row) => isNew(row, newestRun)).length;
  const groups: JobGroup[] = [];
  if (fresh > 0) groups.push({ label: NEW_GROUP, count: fresh, start: 0 });
  const rest = view.rows.length - fresh;
  if (rest > 0) groups.push({ label: EARLIER_GROUP, count: rest, start: fresh });
  return groups;
}
