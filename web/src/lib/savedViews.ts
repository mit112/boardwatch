/*
 * Named filter sets, as the browser stores them: one JSON list under one key, shared by the narrow
 * page's `SavedViews` and the wide Jobs screen, so a view saved on either applies on both.
 *
 * `localStorage`, unlike the session-scoped filters themselves: a saved view is a choice the reader
 * made to keep. Every access is wrapped, because storage throws outright when disabled, and a page
 * that cannot remember a view must still be a page that works.
 */

import type { JobViewId } from "../components/desk/contracts";
import { parseSortState } from "./sort";
import type { SortState } from "./sort";

export const STORAGE_KEY = "boardwatch.queue.views";

/** One saved view. Values are kept as the page's own session encodings, so restoring one goes
 *  through the same decoders a reload does and an out-of-catalog value is dropped there. */
export type QueueView = Record<string, string>;

export interface Saved {
  name: string;
  view: QueueView;
}

export function readSaved(): Saved[] {
  try {
    const parsed: unknown = JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? "[]");
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (entry): entry is Saved =>
        typeof entry === "object" &&
        entry !== null &&
        typeof (entry as Saved).name === "string" &&
        typeof (entry as Saved).view === "object" &&
        (entry as Saved).view !== null &&
        // Every value a string, as this module writes them: storage is editable by anything on
        // the origin, and a number restored into the filter box would throw on its first `.trim()`.
        Object.values((entry as Saved).view).every((value) => typeof value === "string"),
    );
  } catch {
    return [];
  }
}

export function writeSaved(saved: Saved[]): boolean {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(saved));
    return true;
  } catch {
    return false;
  }
}


/*
 * What the wide Jobs screen puts into a view and takes out of one. The format is the narrow page's
 * own (a flat map of strings), so a view saved on either page applies on both: the wide screen
 * writes the keys it has and leaves the rest empty, and adds one more, `list`, which the narrow
 * page ignores. A view from the narrow page has no `list`, so its `lens` names the list instead.
 */

/** The filters the wide screen has, in the page's own encodings. */
export interface DeskFilterState {
  query: string;
  location: string;
  mode: string;
  board: string;
  hideSimilar: string;
  sort: SortState;
}

const RANKED: SortState = { key: "rank", direction: "asc" };
const sortOf = (view: QueueView): SortState => parseSortState(view["sort"] ?? null) ?? RANKED;

/** The wide screen's list that holds a view's jobs. A name this screen does not have is not one. */
export function listOfView(view: QueueView, lists: readonly JobViewId[]): JobViewId {
  const named = view["list"];
  const found = lists.find((id) => id === named);
  if (found !== undefined) return found;
  // A view from the narrow page: its lens is the only list it names. `all` has no list here.
  return view["lens"] === "hand" ? "hand" : view["lens"] === "auto" ? "auto" : "next";
}

export function deskViewOf(filters: DeskFilterState, list: JobViewId): QueueView {
  return {
    query: filters.query,
    location: filters.location,
    minScore: "",
    board: filters.board,
    mode: filters.mode,
    applyFirst: "",
    hideThin: "",
    hideUnverifiable: "",
    hideSimilar: filters.hideSimilar,
    facet: "",
    reason: "",
    sort: JSON.stringify(filters.sort),
    lens: list === "hand" || list === "auto" ? list : "all",
    reviewOnly: "",
    list,
  };
}

export function deskFiltersOf(view: QueueView): DeskFilterState {
  return {
    query: view["query"] ?? "",
    location: view["location"] ?? "",
    mode: view["mode"] ?? "",
    board: view["board"] ?? "",
    hideSimilar: view["hideSimilar"] ?? "",
    sort: sortOf(view),
  };
}

/** Whether the screen still shows what the view holds. Only what the screen has is compared. */
export function sameDeskView(
  view: QueueView,
  filters: DeskFilterState,
  list: JobViewId,
  lists: readonly JobViewId[],
): boolean {
  const held = deskFiltersOf(view);
  return (
    listOfView(view, lists) === list &&
    held.query === filters.query &&
    held.location === filters.location &&
    held.mode === filters.mode &&
    held.board === filters.board &&
    held.hideSimilar === filters.hideSimilar &&
    held.sort.key === filters.sort.key &&
    held.sort.direction === filters.sort.direction
  );
}

/** Whether a view would change anything: no search, no filter and the default order is nothing to keep. */
export function isPlainDesk(filters: DeskFilterState): boolean {
  return (
    filters.query.trim() === "" &&
    filters.location.trim() === "" &&
    filters.mode === "" &&
    filters.board === "" &&
    filters.hideSimilar === "" &&
    filters.sort.key === RANKED.key &&
    filters.sort.direction === RANKED.direction
  );
}
