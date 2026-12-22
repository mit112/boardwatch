import type { AppliedRow } from "../api/types";

export const SORT_DIRECTIONS = ["asc", "desc"] as const;
export type SortDirection = (typeof SORT_DIRECTIONS)[number];

/** `null` always sorts last, in both directions: absence is not a low value. */
function compareNullable(a: number | null, b: number | null, direction: SortDirection): number {
  if (a === null && b === null) return 0;
  if (a === null) return 1;
  if (b === null) return -1;
  return direction === "asc" ? a - b : b - a;
}

function compareText(a: string | null, b: string | null, direction: SortDirection): number {
  if (a === null && b === null) return 0;
  if (a === null) return 1;
  if (b === null) return -1;
  const result = a.localeCompare(b);
  return direction === "asc" ? result : -result;
}

/*
 * The applied page's sort. "null sorts last in both directions" is one rule for every column.
 */
export const APPLIED_SORT_KEYS = ["date", "company", "posting_status", "follow_up"] as const;
export type AppliedSortKey = (typeof APPLIED_SORT_KEYS)[number];

export interface AppliedSortState {
  key: AppliedSortKey;
  direction: SortDirection;
}

/**
 * When the application was MADE, as a sortable number, or `null` when nothing can say.
 *
 * `submitted_at` first and `created_at` only as the fallback: the first is the date the owner is
 * looking for, and it is absent exactly for an attempt that never reached `applied`, where when
 * boardwatch learned of the row is the only date there is. `?? null` at both reads because an
 * older server omits a key entirely, and `Number.isNaN` because an unparseable string must sort
 * as absence rather than as `NaN`, which compares false against everything.
 */
export function appliedAt(row: AppliedRow): number | null {
  const stamp = row.submitted_at ?? row.created_at ?? null;
  if (stamp == null) return null;
  const parsed = Date.parse(stamp);
  return Number.isNaN(parsed) ? null : parsed;
}

export function sortAppliedRows(rows: AppliedRow[], sort: AppliedSortState): AppliedRow[] {
  const copy = [...rows];
  copy.sort((a, b) => {
    switch (sort.key) {
      case "date":
        return compareNullable(appliedAt(a), appliedAt(b), sort.direction);
      case "company":
        return compareText(a.company ?? null, b.company ?? null, sort.direction);
      case "posting_status":
        return compareText(a.posting_status ?? null, b.posting_status ?? null, sort.direction);
      /* The same comparator the queue's `follow_up` uses, for the same two reasons: ISO-8601
         dates sort lexicographically exactly as they sort chronologically, and `compareText` is
         what puts an absent value LAST in BOTH directions — an application with no follow-up is
         not the soonest one. */
      case "follow_up":
        return compareText(a.follow_up ?? null, b.follow_up ?? null, sort.direction);
    }
  });
  return copy;
}

/** The applied page's search box: company, title and location, the same three the queue's box
 *  reads, so a match is always something the reader can see on the row. */
export function matchesAppliedQuery(row: AppliedRow, query: string): boolean {
  if (query === "") return true;
  const needle = query.toLowerCase();
  return [row.company, row.title, row.location].some(
    (field) => field != null && field.toLowerCase().includes(needle),
  );
}
