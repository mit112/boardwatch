import { useCallback, useMemo, useState } from "react";

import type { ApplyRoute, QueueCounts, QueueResponse, QueueRow, ReviewReason } from "../api/types";
import { applicationSite } from "../lib/applicationSite";
import { LENSES } from "../components/QueueSummary";
import type { Lens } from "../components/QueueSummary";
import type { QueueView } from "../components/SavedViews";
import { QUEUE_FACETS } from "../components/StatusBand";
import type { QueueFacet } from "../components/StatusBand";
import type { RouteParams } from "./useHashRoute";
import type { Removal } from "./useQueueData";
import { isFollowUpDue } from "../lib/format";
import { isApplyFirst } from "../lib/jobStatus";
import {
  REVIEW_REASON_LABELS,
  countReviewReasons,
} from "../lib/reviewReasons";
import { firstOfEachGroup, similarGroups } from "../lib/similar";
import { matchesLocation, matchesQuery, parseSortState, sortRows } from "../lib/sort";
import type { SortState } from "../lib/sort";

/*
 * Working state kept across a tab switch and a reload, in `sessionStorage` and never in
 * `localStorage`: this is what the reader is doing RIGHT NOW, so it should die with the tab rather
 * than greet them a week later with a filter they have forgotten setting.
 *
 * Every access is wrapped, exactly as `api/token.ts` wraps its own: storage throws outright when
 * it is disabled or the quota is gone, and a viewer that cannot remember a filter must still be a
 * viewer that runs.
 */
function readSession(key: string): string | null {
  try {
    return window.sessionStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeSession(key: string, value: string): void {
  try {
    window.sessionStorage.setItem(key, value);
  } catch {
    /* Remembering is a convenience; failing to remember is never a page failure. */
  }
}

/*
 * The queue's working state, restored on mount and written on every change. Taking the Runs tab
 * and coming back used to throw away the filter text, the score floor, both facets and both sort
 * orders — all of it re-entered by hand, every time.
 *
 * The decoders are the enforcement point for the closed catalogs. Storage outlives a bundle
 * upgrade, so a stored facet or sort key can name a member this build no longer has: it is
 * DISCARDED whole rather than passed through as a tenth bucket or repaired into something valid.
 */
const QUEUE_KEYS = {
  query: "boardwatch.queue.query",
  location: "boardwatch.queue.location",
  lens: "boardwatch.queue.lens",
  reviewOnly: "boardwatch.queue.reviewOnly",
  minScore: "boardwatch.queue.minScore",
  board: "boardwatch.queue.board",
  mode: "boardwatch.queue.mode",
  applyFirst: "boardwatch.queue.applyFirst",
  hideThin: "boardwatch.queue.hideThin",
  hideUnverifiable: "boardwatch.queue.hideUnverifiable",
  hideSimilar: "boardwatch.queue.hideSimilar",
  facet: "boardwatch.queue.facet",
  reason: "boardwatch.queue.reason",
  sort: "boardwatch.queue.sort",
} as const;

/** The `mode` select value for a row whose board states no remote policy. */
export const NO_MODE = "(not stated)";

const decodeText = (raw: string | null): string | null => raw;
const encodeText = (value: string): string => value;

/*
 * `review` is a LANE, not a row facet, so it cannot be switched on here. A stored or saved `review`
 * facet decodes to nothing, and `applyView` turns it into the Needs review filter instead.
 */
type RowFacet = Exclude<QueueFacet, "review">;

const decodeFacet = (raw: string | null): RowFacet | null =>
  raw !== "review" && (QUEUE_FACETS as readonly string[]).includes(raw ?? "")
    ? (raw as RowFacet)
    : null;

/* A row from a viewer older than the field reads as `hand`, the route with no promise. */
const routeOf = (row: QueueRow): ApplyRoute => row.apply_route ?? "hand";

const LENS_KEYS = LENSES.map((entry) => entry.key) as readonly string[];
const decodeLens = (raw: string | null): Lens | null => {
  // A session or saved view from before the route lists; the two lane lists have no successor list.
  if (raw === "manual") return "hand";
  return raw !== null && LENS_KEYS.includes(raw) ? (raw as Lens) : null;
};
const encodeLens = (value: Lens): string => value;
const encodeFacet = (value: RowFacet | null): string => value ?? "";

/**
 * What a facet is called in prose — the "Showing …" sentence and the empty-list hint. The wire
 * member is not the words: `judge_unjudged only` is a field name, and the reader clicked a cell
 * labelled `not judged`.
 */
const FACET_LABELS: Record<RowFacet, string> = {
  eligible: "rules found no blocker",
  uncertain: "some requirements not confirmed",
  judge_eligible: "independent review found no blocker",
  judge_uncertain: "independent review unsure",
  judge_unjudged: "not independently reviewed",
  follow_up_due: "follow-up due",
  new: "new since your last visit",
};

/**
 * Whether one row passes a ROW-LEVEL facet. `review` is excluded from the parameter because it is
 * a LANE rather than a row predicate — both call sites answer it before they ever reach here — so
 * this switch stays exhaustive over the closed catalog and a member added to `QUEUE_FACETS` is a
 * compile error rather than a silent `false` that empties the list.
 */
function matchesFacet(
  row: QueueRow,
  facet: RowFacet,
  newIds: ReadonlySet<number>,
): boolean {
  switch (facet) {
    case "eligible":
    case "uncertain":
      return row.verdict === facet;
    case "judge_eligible":
      return row.judge_verdict === "eligible";
    case "judge_uncertain":
      return row.judge_verdict === "uncertain";
    /* `== null`, never `=== null`: an older server omits `judge_verdict` entirely, and "the
       server cannot say" is the same statement as "the gate has not spoken". */
    case "judge_unjudged":
      return row.judge_verdict == null;
    /* `<=` today on the BROWSER's calendar, which is the server's own: the viewer only ever
       talks to loopback. `isFollowUpDue` guards `== null` for a server that omits the field. */
    case "follow_up_due":
      return isFollowUpDue(row.follow_up);
    /* Membership, never a re-derivation from `delivered_run_id`: the set is computed ONCE per
       load (see `adopt`) precisely so it cannot move under the reader, and comparing against a
       watermark here would re-answer the question on every render against a watermark that has
       already advanced. */
    case "new":
      return newIds.has(row.posting_id);
  }
}

const decodeReason = (raw: string | null): ReviewReason | null =>
  raw !== null && raw in REVIEW_REASON_LABELS ? (raw as ReviewReason) : null;
const encodeReason = (value: ReviewReason | null): string => value ?? "";

const encodeSort = (value: SortState): string => JSON.stringify(value);

/**
 * `useState` that reads its initial value from `sessionStorage` and writes every later one back.
 *
 * `decode` and `encode` must be module-level functions: an inline arrow would be a new identity on
 * every render and the setter would stop being stable, which is what the callers below rely on.
 */
function useSessionState<T>(
  key: string,
  fallback: T,
  decode: (raw: string | null) => T | null,
  encode: (value: T) => string,
): [T, (next: T) => void] {
  const [value, setValue] = useState<T>(() => decode(readSession(key)) ?? fallback);
  const set = useCallback(
    (next: T) => {
      setValue(next);
      writeSession(key, encode(next));
    },
    [key, encode],
  );
  return [value, set];
}

/** What the filters hook reads from the rest of the page. */
export interface QueueFiltersInput {
  data: QueueResponse | null;
  removed: ReadonlyMap<number, Removal>;
  newIds: ReadonlySet<number>;
  /** The `run` in the URL; `null` is every run. */
  runFilter: number | null;
  setRouteParams: (patch: Partial<RouteParams>) => void;
}

export interface QueueFilters {
  routing: QueueResponse["apply_routes"];
  availableLenses: readonly Lens[];
  lens: Lens;
  setLens: (next: Lens) => void;
  reviewOnly: boolean;
  query: string;
  setQuery: (next: string) => void;
  location: string;
  setLocation: (next: string) => void;
  minScore: string;
  setMinScore: (next: string) => void;
  board: string;
  setBoard: (next: string) => void;
  mode: string;
  setMode: (next: string) => void;
  applyFirst: string;
  setApplyFirst: (next: string) => void;
  hideThin: string;
  setHideThin: (next: string) => void;
  hideUnverifiable: string;
  setHideUnverifiable: (next: string) => void;
  hideSimilar: string;
  setHideSimilar: (next: string) => void;
  facet: RowFacet | null;
  reasonFacet: ReviewReason | null;
  sort: SortState;
  setSort: (next: SortState) => void;
  toggleReason: (next: ReviewReason) => void;
  toggleFacet: (next: QueueFacet) => void;
  currentView: QueueView;
  applyView: (view: QueueView) => void;
  moreActive: number;
  activeFilters: string[];
  resetFilters: () => void;
  emptyHint: string;
  /** The lists, after the filters, the facets, the sort and the fold. */
  filtered: QueueRow[];
  filteredReview: QueueRow[];
  filteredManual: QueueRow[];
  sortedApply: QueueRow[];
  sortedReview: QueueRow[];
  similarApply: ReturnType<typeof similarGroups>;
  similarReview: ReturnType<typeof similarGroups>;
  visible: QueueRow[];
  visibleReview: QueueRow[];
  visibleManual: QueueRow[];
  reviewFilterOn: boolean;
  /** THE VISIBLE ORDER: what "next job", the position count and the apply session walk. */
  navList: QueueRow[];
  lensCounts: Record<Lens, number>;
  boardCounts: [string, number][];
  modeCounts: [string, number][];
  reasonCounts: ReturnType<typeof countReviewReasons>;
  bandCounts: QueueCounts;
  lensLabel: string;
  laneTotal: number;
  newTotal: number;
  followUpsDue: number;
}

export function useQueueFilters({
  data,
  removed,
  newIds,
  runFilter,
  setRouteParams,
}: QueueFiltersInput): QueueFilters {
  /*
   * Which list the page is showing: how each job gets applied to, or every job. A view of what
   * the server serves, and independent of the review lane, which is a section inside each list.
   * The default is All jobs, so the page never opens on an empty list with the work one click away.
   */
  const [lensPref, setLensPref] = useSessionState<Lens | null>(
    QUEUE_KEYS.lens,
    null,
    decodeLens,
    (value) => value ?? "",
  );

  /* Needs review is a filter across the lists now: which lists a job is in does not depend on it. */
  const [reviewOnly, setReviewOnly] = useSessionState(
    QUEUE_KEYS.reviewOnly,
    false,
    (raw) => raw === "1",
    (value) => (value ? "1" : ""),
  );

  const [query, setQuery] = useSessionState(QUEUE_KEYS.query, "", decodeText, encodeText);
  // A place, matched against every location a posting lists. "" is everywhere.
  const [location, setLocation] = useSessionState(QUEUE_KEYS.location, "", decodeText, encodeText);
  const [minScore, setMinScore] = useSessionState(
    QUEUE_KEYS.minScore,
    "",
    decodeText,
    encodeText,
  );
  // The application site to show; "" is every board.
  const [board, setBoard] = useSessionState(QUEUE_KEYS.board, "", decodeText, encodeText);
  // Work mode is the row's own `remote_policy`; "" is every mode and NO_MODE is "the board states none".
  const [mode, setMode] = useSessionState(QUEUE_KEYS.mode, "", decodeText, encodeText);
  const [applyFirst, setApplyFirst] = useSessionState(
    QUEUE_KEYS.applyFirst,
    "",
    decodeText,
    encodeText,
  );
  const [hideThin, setHideThin] = useSessionState(QUEUE_KEYS.hideThin, "", decodeText, encodeText);
  const [hideUnverifiable, setHideUnverifiable] = useSessionState(
    QUEUE_KEYS.hideUnverifiable,
    "",
    decodeText,
    encodeText,
  );
  // Fold leads at one company under one title into the best-placed one (`lib/similar`).
  const [hideSimilar, setHideSimilar] = useSessionState(
    QUEUE_KEYS.hideSimilar,
    "",
    decodeText,
    encodeText,
  );
  /*
   * The verdict facet from the status band, shared across BOTH lanes exactly like `query` and
   * `minScore` — it expresses "what am I looking for", which spans the apply queue and the review
   * list. `null` is "all". Applied AFTER `filtered`/`filteredReview` below, never inside them, so
   * the band's own counts stay put and the reader can switch straight from one facet to another
   * instead of the cell they need to click dropping to zero.
   */
  const [facet, setFacet] = useSessionState<RowFacet | null>(
    QUEUE_KEYS.facet,
    null,
    decodeFacet,
    encodeFacet,
  );
  /*
   * The REVIEW-REASON facet, alongside the verdict one and composed with it. Every review row
   * already carried its reason as a chip and nothing could filter by one, so on a 149-lead lane
   * the chips were nine repeating labels to scan past rather than a control. Applied after
   * `filteredReview` for the same reason the verdict facet is: the chip counts must not collapse
   * to the current selection, or the chip the reader wants next reads zero.
   */
  const [reasonFacet, setReasonFacet] = useSessionState<ReviewReason | null>(
    QUEUE_KEYS.reason,
    null,
    decodeReason,
    encodeReason,
  );
  const [sort, setSort] = useSessionState<SortState>(
    QUEUE_KEYS.sort,
    { key: "rank", direction: "asc" },
    parseSortState,
    encodeSort,
  );

  const routing = data?.apply_routes;
  /* Without routing every job is `hand`, so the lists that only routing can fill are not offered. */
  const availableLenses: readonly Lens[] = [
    ...(routing?.configured === true ? (["auto"] as const) : []),
    "hand",
    ...(routing?.configured === true ? (["unresolved"] as const) : []),
    "all",
  ];
  const lens: Lens = lensPref !== null && availableLenses.includes(lensPref) ? lensPref : "all";

  /*
   * Rank is the array POSITION, and there are now two arrays — so each lane is ranked within
   * itself, 1..n. Sharing one map across both would print a review lane starting at rank 380,
   * which reads as "worse than everything above" when it is a different list entirely.
   */
  const rankByPosting = useMemo(() => {
    const map = new Map<number, number>();
    (data?.rows ?? []).forEach((row, index) => {
      map.set(row.posting_id, index + 1);
    });
    return map;
  }, [data]);

  const reviewRankByPosting = useMemo(() => {
    const map = new Map<number, number>();
    (data?.review ?? []).forEach((row, index) => {
      map.set(row.posting_id, index + 1);
    });
    return map;
  }, [data]);

  const reviewRankOf = useCallback(
    (row: QueueRow) => reviewRankByPosting.get(row.posting_id) ?? 0,
    [reviewRankByPosting],
  );

  const rankOf = useCallback(
    (row: QueueRow) => rankByPosting.get(row.posting_id) ?? 0,
    [rankByPosting],
  );

  /*
   * ONE predicate for both lists. The toolbar's filters apply to the apply lane AND the review
   * lane: a filter that silently skipped one would make it look empty for a query that matches,
   * which is the worst version of this feature — a reader concludes there is nothing to review
   * when there is.
   *
   * A null score is not below a floor, it is unmeasured — so a floor excludes it rather than
   * silently treating "unknown" as zero.
   */
  const passesFilters = useCallback(
    (row: QueueRow): boolean => {
      const floor = minScore.trim() === "" ? null : Number(minScore);
      if (removed.has(row.posting_id)) return false;
      if (runFilter !== null && row.delivered_run_id !== runFilter) return false;
      if (!matchesQuery(row, query.trim())) return false;
      if (!matchesLocation(row, location.trim())) return false;
      if (board !== "" && applicationSite(row.apply_url) !== board) return false;
      if (mode !== "" && (row.remote_policy ?? NO_MODE) !== mode) return false;
      if (applyFirst !== "" && !isApplyFirst(row)) return false;
      if (hideThin !== "" && row.thin_jd) return false;
      if (hideUnverifiable !== "" && row.status === "unverifiable") return false;
      if (floor !== null && !Number.isNaN(floor) && (row.score === null || row.score < floor)) {
        return false;
      }
      return true;
    },
    [removed, runFilter, query, location, minScore, board, mode, applyFirst, hideThin, hideUnverifiable],
  );

  const filtered = useMemo(() => (data?.rows ?? []).filter(passesFilters), [data, passesFilters]);

  /* Applied BEFORE the "similar" fold, so a job is never folded under one listed in another list. */
  const inLens = useCallback(
    (row: QueueRow) => lens === "all" || routeOf(row) === lens,
    [lens],
  );

  const sortedApply = useMemo(() => {
    // The verdict facets narrow it; `null` shows all.
    const base = (
      facet === null ? filtered : filtered.filter((row) => matchesFacet(row, facet, newIds))
    ).filter(inLens);
    return sortRows(base, sort, rankOf);
  }, [filtered, facet, newIds, sort, rankOf, inLens]);
  /* Counted BEFORE the fold, so a folded group's one visible row still says how many it stands
     for. Folding last keeps the best-placed lead of each group, in whatever order is sorting. */
  const similarApply = useMemo(() => similarGroups(sortedApply), [sortedApply]);
  const visible = useMemo(
    () => (hideSimilar === "" ? sortedApply : firstOfEachGroup(sortedApply)),
    [sortedApply, hideSimilar],
  );

  const filteredReview = useMemo(
    () => (data?.review ?? []).filter(passesFilters),
    [data, passesFilters],
  );

  const sortedReview = useMemo(() => {
    // A verdict facet reaches the review lane too: a review lead can be `eligible` — held only for
    // its location — so filtering "eligible" while skipping this list is the documented "make the
    // review list look empty for a matching filter" failure. `review` shows the whole lane.
    const byVerdict =
      facet === null
        ? filteredReview
        : filteredReview.filter((row) => matchesFacet(row, facet, newIds));
    const base = (
      reasonFacet === null
        ? byVerdict
        : byVerdict.filter((row) => row.review_reason === reasonFacet)
    ).filter(inLens);
    return sortRows(base, sort, reviewRankOf);
  }, [filteredReview, facet, reasonFacet, newIds, sort, reviewRankOf, inLens]);
  const similarReview = useMemo(() => similarGroups(sortedReview), [sortedReview]);

  /*
   * The jobs the owner moved out of both lanes to apply to themselves, listed under Apply by hand
   * and All jobs. The same
   * filters and verdict facet as the apply lane, in the server's order, and never folded — the
   * owner chose every one of these, so hiding one behind a "similar" fold would hide a decision.
   */
  const filteredManual = useMemo(
    () => (data?.manual ?? []).filter(passesFilters),
    [data, passesFilters],
  );
  const visibleManual = useMemo(() => {
    if (lens !== "hand" && lens !== "all") return [];
    const base =
      facet === null
        ? filteredManual
        : filteredManual.filter((row) => matchesFacet(row, facet, newIds));
    return sortRows(base, sort, () => 0);
  }, [filteredManual, facet, newIds, sort, lens]);
  const visibleReview = useMemo(
    () => (hideSimilar === "" ? sortedReview : firstOfEachGroup(sortedReview)),
    [sortedReview, hideSimilar],
  );

  /*
   * THE VISIBLE ORDER: the one sequence "next job", the position count, the previous/next buttons
   * and the apply session all walk. It is exactly what the reader sees, top to bottom, under the
   * current list, filters, sort and fold — never a re-ranked or re-derived order, and never a job
   * outside the list on screen.
   */
  const reviewFilterOn = reviewOnly || reasonFacet !== null;
  const navList = useMemo<QueueRow[]>(
    () => (reviewFilterOn ? visibleReview : [...visible, ...visibleReview, ...visibleManual]),
    [reviewFilterOn, visible, visibleReview, visibleManual],
  );

  /*
   * Each list's count is the number of jobs IN THAT LIST matching the search, place and filters.
   * The three routes are disjoint, and a moved job is `hand` alone, which is the only reason "All
   * jobs" may be their sum.
   */
  const lensCounts = useMemo<Record<Lens, number>>(() => {
    const lanes = [...filtered, ...filteredReview];
    const routed = (route: ApplyRoute) => lanes.filter((row) => routeOf(row) === route).length;
    return {
      auto: routed("auto"),
      hand: routed("hand") + filteredManual.length,
      unresolved: routed("unresolved"),
      all: lanes.length + filteredManual.length,
    };
  }, [filtered, filteredReview, filteredManual]);

  const bandCounts: QueueCounts = useMemo(() => {
    let appliedDelta = 0;
    let skippedDelta = 0;
    let reportedDelta = 0;
    for (const kind of removed.values()) {
      if (kind === "applied") appliedDelta += 1;
      else if (kind === "skipped") skippedDelta += 1;
      else if (kind === "reported") reportedDelta += 1;
    }
    return {
      // Recomputed against the active filter.
      in_queue: filtered.length,
      eligible: filtered.filter((row) => row.verdict === "eligible").length,
      uncertain: filtered.filter((row) => row.verdict === "uncertain").length,
      // Recomputed against the active filter, exactly as the two above are and for the same
      // reason: the cell has to agree with the list the reader is looking at. Facet-BLIND, like
      // every cell here — `filtered` is the text, score-floor and run filters, never the facet,
      // so clicking one cell cannot drop the cell the reader clicks next to zero.
      judge_eligible: filtered.filter((row) => row.judge_verdict === "eligible").length,
      judge_uncertain: filtered.filter((row) => row.judge_verdict === "uncertain").length,
      // `== null`, never `=== null`: an older server omits the field, and "the server cannot say"
      // reads as "the gate has not spoken" rather than throwing off the count.
      judge_unjudged: filtered.filter((row) => row.judge_verdict == null).length,
      // Recomputed against the active filter like the five above, and over the APPLY lane like
      // every cell here: `filtered` is that lane. The FACET reaches both lanes, as the verdict
      // and `judge_*` facets do, so clicking this cell can show MORE rows than the number on
      // it — the count answers "how much of the work list is due", and the filter answers "show
      // me everything that is due". Recomputing keeps the cell honest while a write is still
      // optimistic and the payload has not been re-fetched.
      follow_up_due: filtered.filter((row) => isFollowUpDue(row.follow_up)).length,
      // Passed through, NOT recomputed: an ineligible lead is never in `rows`, so no
      // client-side filter can see one. Recomputing it here would always yield 0 and quietly
      // contradict the server.
      ineligible: data?.counts.ineligible ?? 0,
      // Passed through for the same reason as `ineligible`: a closed posting is drained on disk,
      // so it is never a row and no client-side filter can see one.
      closed: data?.counts.closed ?? 0,
      // Passed through for the same reason again: a lane copy is drained to `_lane_copy` and is
      // never a row.
      lane_copy: data?.counts.lane_copy ?? 0,
      // Recomputed against the active filter, unlike `ineligible`: a review lead IS in the
      // payload, so a client-side filter can see one and the cell must agree with the list the
      // reader is looking at.
      review: filteredReview.length,
      applied_ever: (data?.counts.applied_ever ?? 0) + appliedDelta,
      skipped: (data?.counts.skipped ?? 0) + skippedDelta,
      reported: (data?.counts.reported ?? 0) + reportedDelta,
      manual: data?.counts.manual ?? 0,
      // Run-scoped facts, not filter-scoped: they come from the server unchanged.
      delivered_last_run: data?.counts.delivered_last_run ?? 0,
      last_run_finished: data?.counts.last_run_finished ?? null,
    };
  }, [filtered, filteredReview, removed, data]);

  /*
   * Counted over the WHOLE lane, never over `visibleReview`: these counts are the menu, and a menu
   * that re-counts itself against its own selection offers one entry with the number you already
   * chose and zeroes beside everything else.
   */
  const boardCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const row of [...(data?.rows ?? []), ...(data?.review ?? []), ...(data?.manual ?? [])]) {
      const site = applicationSite(row.apply_url);
      if (site !== null) counts.set(site, (counts.get(site) ?? 0) + 1);
    }
    return [...counts].sort(([a], [b]) => a.localeCompare(b));
  }, [data]);
  const modeCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const row of [...(data?.rows ?? []), ...(data?.review ?? []), ...(data?.manual ?? [])]) {
      const key = row.remote_policy ?? NO_MODE;
      counts.set(key, (counts.get(key) ?? 0) + 1);
    }
    return [...counts].sort(([a], [b]) => a.localeCompare(b));
  }, [data]);
  const reasonCounts = useMemo(() => countReviewReasons(data?.review ?? []), [data]);

  const setLens = useCallback(
    (next: Lens) => {
      setLensPref(next);
    },
    [setLensPref],
  );

  const toggleReason = useCallback(
    (next: ReviewReason) => {
      const clearing = reasonFacet === next;
      setReasonFacet(clearing ? null : next);
      // A reason narrows to review jobs across the routes, so choosing one shows every route: a
      // filter whose entire result is on a list that is not on screen would look like an empty page.
      if (!clearing) setLensPref("all");
    },
    [reasonFacet, setReasonFacet, setLensPref],
  );

  // Clicking the active facet's cell again clears it — one control, both directions.
  const toggleFacet = useCallback(
    (next: QueueFacet) => {
      if (next === "review") {
        // A lane, not a row predicate, so it hides the sections instead of filtering their rows.
        setFacet(null);
        setReviewOnly(!reviewOnly);
        return;
      }
      const clearing = facet === next;
      setFacet(clearing ? null : next);
      // A facet reaches both lanes, so turning one on shows both: the number that was clicked
      // counts jobs across them, and a list that held back half of those would disagree with it.
      if (!clearing) setLensPref("all");
    },
    [facet, reviewOnly, setFacet, setLensPref, setReviewOnly],
  );

  /*
   * The view a saved view captures and restores: every filter, the facet, the list and the sort,
   * each in its session encoding. Restoring decodes through the same functions a reload uses, so a
   * view saved by an older bundle with a facet this one no longer knows drops that facet instead of
   * applying it — and a view saved with the old `review` facet turns on the Needs review filter.
   */
  const currentView: QueueView = {
    query,
    location,
    minScore,
    board,
    mode,
    applyFirst,
    hideThin,
    hideUnverifiable,
    hideSimilar,
    facet: encodeFacet(facet),
    reason: encodeReason(reasonFacet),
    sort: encodeSort(sort),
    lens: encodeLens(lens),
    reviewOnly: reviewOnly ? "1" : "",
  };
  const applyView = (view: QueueView) => {
    setQuery(view["query"] ?? "");
    setLocation(view["location"] ?? "");
    setMinScore(view["minScore"] ?? "");
    setBoard(view["board"] ?? "");
    setMode(view["mode"] ?? "");
    setApplyFirst(view["applyFirst"] ?? "");
    setHideThin(view["hideThin"] ?? "");
    setHideUnverifiable(view["hideUnverifiable"] ?? "");
    setHideSimilar(view["hideSimilar"] ?? "");
    setFacet(decodeFacet(view["facet"] ?? null));
    const reason = decodeReason(view["reason"] ?? null);
    setReasonFacet(reason);
    setReviewOnly(view["reviewOnly"] === "1" || view["facet"] === "review" || view["lens"] === "review");
    setLensPref(reason !== null ? "all" : decodeLens(view["lens"] ?? null));
    setSort(parseSortState(view["sort"] ?? null) ?? { key: "rank", direction: "asc" });
  };

  /* What the reader turned on, in words, so "Reset filters" is obviously the way back out. Each
     entry is one lever; the count behind "More filters" is how many of them it holds. */
  const moreActive = [
    board !== "",
    minScore.trim() !== "",
    hideThin !== "",
    hideUnverifiable !== "",
    hideSimilar !== "",
  ].filter(Boolean).length;
  const activeFilters = [
    query.trim() === "" ? null : `“${query.trim()}”`,
    location.trim() === "" ? null : `places matching “${location.trim()}”`,
    mode === "" ? null : mode === NO_MODE ? "no work arrangement stated" : mode,
    applyFirst === "" ? null : "apply first (both checks eligible, résumé ready, no known flags)",
    board === "" ? null : `applications on ${board}`,
    minScore.trim() === "" ? null : `ranking score of at least ${minScore.trim()}`,
    hideThin === "" ? null : "very short descriptions hidden",
    hideUnverifiable === "" ? null : "postings that can’t be verified hidden",
    hideSimilar === "" ? null : "similar roles collapsed",
    facet === null ? null : FACET_LABELS[facet],
    reasonFacet === null ? null : REVIEW_REASON_LABELS[reasonFacet],
    reviewOnly ? "jobs that need review" : null,
  ].filter((entry): entry is string => entry !== null);
  const resetFilters = () => {
    setQuery("");
    setLocation("");
    setMode("");
    setApplyFirst("");
    setBoard("");
    setMinScore("");
    setHideThin("");
    setHideUnverifiable("");
    setHideSimilar("");
    setFacet(null);
    setReasonFacet(null);
    setReviewOnly(false);
    if (runFilter !== null) setRouteParams({ run: null });
  };

  // The empty list must name the lever that emptied it.
  const emptyHint =
    activeFilters.length === 0
      ? "There is nothing in this list yet."
      : "Reset the filters above, or loosen one of them.";

  const lensLabel = LENSES.find((entry) => entry.key === lens)?.label ?? "Jobs";
  /* Before the filters, so "Showing X of Y" can say how much a filter is hiding. */
  const laneTotal =
    [...(data?.rows ?? []), ...(data?.review ?? [])].filter(inLens).length +
    (lens === "hand" || lens === "all" ? (data?.manual?.length ?? 0) : 0);

  /* Jobs due or new across BOTH lists, after the filters — the figures the summary prints. */
  const bothFiltered = useMemo(() => [...filtered, ...filteredReview], [filtered, filteredReview]);
  const newTotal = useMemo(
    () => bothFiltered.filter((row) => newIds.has(row.posting_id)).length,
    [bothFiltered, newIds],
  );
  const followUpsDue = useMemo(
    () => bothFiltered.filter((row) => isFollowUpDue(row.follow_up)).length,
    [bothFiltered],
  );

  return {
    routing,
    availableLenses,
    lens,
    setLens,
    reviewOnly,
    query,
    setQuery,
    location,
    setLocation,
    minScore,
    setMinScore,
    board,
    setBoard,
    mode,
    setMode,
    applyFirst,
    setApplyFirst,
    hideThin,
    setHideThin,
    hideUnverifiable,
    setHideUnverifiable,
    hideSimilar,
    setHideSimilar,
    facet,
    reasonFacet,
    sort,
    setSort,
    toggleReason,
    toggleFacet,
    currentView,
    applyView,
    moreActive,
    activeFilters,
    resetFilters,
    emptyHint,
    filtered,
    filteredReview,
    filteredManual,
    sortedApply,
    sortedReview,
    similarApply,
    similarReview,
    visible,
    visibleReview,
    visibleManual,
    reviewFilterOn,
    navList,
    lensCounts,
    boardCounts,
    modeCounts,
    reasonCounts,
    bandCounts,
    lensLabel,
    laneTotal,
    newTotal,
    followUpsDue,
  };
}
