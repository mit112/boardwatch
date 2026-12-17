import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent } from "react";

import {
  disputeRejection,
  manualMany,
  markNotSenior,
  revealFolder,
  skipMany,
  undisputeRejection,
  unmanualMany,
  unmarkNotSenior,
  unskipMany,
} from "../api/client";
import type { QueueRow } from "../api/types";
import { openApplyUrl } from "../components/ApplyLink";
import { PANE_ID } from "../components/DetailPane";
import { ErrorBoundary } from "../components/ErrorBoundary";
import { FILTER_INPUT_ID } from "../components/QueueToolbar";
import { ApplyKitPanel, type ApplyKitHandle } from "../components/desk/ApplyKitPanel";
import { ChecksPanel } from "../components/desk/ChecksPanel";
import type { JobAct, JobView, JobViewId } from "../components/desk/contracts";
import { DeskToolbar } from "../components/desk/DeskToolbar";
import { JobList } from "../components/desk/JobList";
import { JobPanel } from "../components/desk/JobPanel";
import { JobRail } from "../components/desk/JobRail";
import { PickBar } from "../components/desk/PickBar";
import { useApplySession } from "../hooks/useApplySession";
import { useHashRoute } from "../hooks/useHashRoute";
import { useMediaQuery } from "../hooks/useMediaQuery";
import { usePaneDetail } from "../hooks/usePaneDetail";
import { useQueueData } from "../hooks/useQueueData";
import { useQueueFilters } from "../hooks/useQueueFilters";
import { useRecordActions } from "../hooks/useRecordActions";
import { useSettled } from "../hooks/useSettled";
import type { ToastRequest } from "../hooks/useToasts";
import { errorMessage } from "../lib/errorMessage";
import { isoDaysFromToday } from "../lib/format";
import { jobBanner } from "../lib/jobBanner";
import {
  deskFiltersOf,
  deskViewOf,
  listOfView,
  readSaved,
  sameDeskView,
  writeSaved,
} from "../lib/savedViews";
import type { Saved } from "../lib/savedViews";
import { groupsOf, jobViews, rowsForGroups } from "../lib/jobViews";
import { factFor } from "../lib/rowFact";
import { firstOfEachGroup, similarGroups } from "../lib/similar";
import { sortRows } from "../lib/sort";

/*
 * The Jobs screen on a wide window: the lists, the list, the job, and beside it what to check and
 * what to copy. Nothing opens or closes: a job is always selected, and the rest follows it.
 *
 * Selecting records nothing. Data, filters, writes, undo and the lock are the same hooks the
 * narrow page uses, so the two cannot come to mean different things.
 */

const NOTES: Partial<Record<JobViewId, string>> = {
  senior: "Above your level. They never mix with Next up.",
  aside: "Held by a check. Each one says why.",
};
const EMPTY: Record<JobViewId, string> = {
  next: "Nothing to apply to right now.",
  hand: "Nothing to apply to by hand.",
  auto: "Nothing for auto-apply.",
  due: "No follow-ups due.",
  senior: "No senior roles.",
  aside: "Nothing is set aside.",
};
/** The lists a job belongs to one of. `auto` and `due` show jobs these already hold. */
const HOMES: readonly JobViewId[] = ["next", "hand", "senior", "aside"];
/** Opening a job asks the server for its text, so holding `j` must not ask for every one passed. */
const SETTLE_MS = 120;
const FOLLOW_UP_DAYS = 7;
/** A second decision this soon was aimed at the job that has just left: the next one takes its
 *  place under the same button and the same key, and nobody has read it yet. */
const DECISION_LOCK_MS = 600;

const QUIET =
  "rounded-sm text-left text-sm text-fg-2 underline underline-offset-4 hover:text-fg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg";

const isField = (target: EventTarget | null): boolean =>
  target instanceof HTMLElement &&
  (target.isContentEditable || ["INPUT", "SELECT", "TEXTAREA"].includes(target.tagName));

/** True at most once every `ms`: the first caller gets it, and the rest are turned away. */
function useLock(ms: number): () => boolean {
  const until = useRef(0);
  return useCallback(() => {
    const now = Date.now();
    if (now < until.current) return false;
    until.current = now + ms;
    return true;
  }, [ms]);
}

const NO_SHEET = () => undefined;

/** Where picking began, and what was picked before the run from there. */
interface Anchor {
  id: number;
  base: ReadonlySet<number>;
}

const jobs = (count: number): string => `${count.toLocaleString()} ${count === 1 ? "job" : "jobs"}`;
const short = (text: string): string => (text.length > 40 ? `${text.slice(0, 39)}\u2026` : text);
/** How many were turned back, and the first three by name, so the reader knows which. */
const refusedNote = (refused: readonly QueueRow[]): string => {
  const names = refused.slice(0, 3).map((entry) => short(entry.title)).join(", ");
  const rest = refused.length - 3;
  return `${jobs(refused.length)} already decided elsewhere: ${names}${rest > 0 ? ` and ${rest.toLocaleString()} more` : ""}.`;
};

export function DeskPage({ push }: { push: (request: ToastRequest) => void }) {
  const [, , params, setParams] = useHashRoute();
  const setLead = useCallback(
    (patch: Partial<typeof params>) => {
      setParams(patch, true);
    },
    [setParams],
  );
  const queue = useQueueData();
  const { data, loadError, setLoadError, setTokenNonce, stashed, newCount, adopt, refetch, setRemoved } = queue;
  const settledLead = useSettled(params.lead, SETTLE_MS);
  const pane = usePaneDetail({ data, selected: settledLead, setRouteParams: setLead, onSheet: NO_SHEET });
  const { openLead } = pane;
  const filters = useQueueFilters({
    data,
    removed: queue.removed,
    newIds: queue.newIds,
    runFilter: params.run,
    setRouteParams: setParams,
  });
  const { filtered, filteredReview, filteredManual, sort, hideSimilar } = filters;

  /* Saved views: the narrow page's own storage, so a view saved on either page applies on both. */
  const [saved, setSaved] = useState<Saved[]>(readSaved);
  const store = (next: Saved[]): boolean => {
    if (!writeSaved(next)) {
      push({ message: "This browser would not store the view. Storage is disabled or full.", tone: "error" });
      return false;
    }
    setSaved(next);
    return true;
  };

  /* The lists, before and after folding repeats. */
  const views = useMemo<JobView[]>(
    () =>
      data === null
        ? []
        : jobViews({ ...data, rows: filtered, review: filteredReview, manual: filteredManual }),
    [data, filtered, filteredReview, filteredManual],
  );
  const newestRun = useMemo(
    () =>
      data === null
        ? null
        : [...data.rows, ...data.review, ...(data.manual ?? [])].reduce<number | null>(
            (newest, row) =>
              row.delivered_run_id === null ? newest : Math.max(newest ?? 0, row.delivered_run_id),
            null,
          ),
    [data],
  );

  /* The list on screen: the one chosen, else the one holding the job the address names. */
  const [chosen, setChosen] = useState<JobViewId | null>(null);
  const holding = views.find(
    (view) => HOMES.includes(view.id) && view.rows.some((row) => row.posting_id === params.lead),
  );
  const viewId: JobViewId = chosen ?? holding?.id ?? "next";
  const view = views.find((entry) => entry.id === viewId);

  const [picks, setPicks] = useState<{ ids: ReadonlySet<number>; anchor: Anchor | null }>({
    ids: new Set(),
    anchor: null,
  });
  const picked = picks.ids;
  const ranked = sort.key === "rank";
  const shown = useMemo(() => {
    if (view === undefined) return { rows: [], groups: [], folded: new Map<number, number>() };
    const ordered = ranked ? rowsForGroups(view, newestRun) : sortRows(view.rows, sort, () => 0);
    const similar = similarGroups(ordered);
    const rows = hideSimilar === "" ? ordered : firstOfEachGroup(ordered);
    const folded = new Map<number, number>();
    if (hideSimilar !== "") {
      for (const row of rows) folded.set(row.posting_id, (similar.get(row.posting_id)?.count ?? 1) - 1);
    }
    return { rows, groups: ranked ? groupsOf({ ...view, rows }, newestRun) : [], folded };
  }, [view, ranked, newestRun, sort, hideSimilar]);
  const { rows, groups, folded } = shown;
  const factOf = useMemo(() => factFor(rows), [rows]);

  /* Picked, in list order. */
  const pickedRows = useMemo(() => rows.filter((entry) => picked.has(entry.posting_id)), [rows, picked]);
  const clearPicks = useCallback(() => {
    setPicks((current) => (current.ids.size === 0 ? current : { ids: new Set(), anchor: null }));
  }, []);
  // A new list, search, filter or order is a new question: what was picked answered the old one.
  const { query, location: place, mode, board } = filters;
  const question = [viewId, query, place, mode, board, hideSimilar, sort.key, sort.direction, params.run].join("\u0000");
  const [asked, setAsked] = useState(question);
  if (asked !== question) {
    setAsked(question);
    clearPicks();
  }
  // A picked job that leaves the list is no longer picked.
  if (pickedRows.length !== picked.size) {
    setPicks({ ids: new Set(pickedRows.map((entry) => entry.posting_id)), anchor: null });
  }
  const toggle = (target: QueueRow) => {
    const next = new Set(picked);
    if (!next.delete(target.posting_id)) next.add(target.posting_id);
    setPicks({ ids: next, anchor: { id: target.posting_id, base: next } });
  };
  const range = (target: QueueRow, from: QueueRow) => {
    const start =
      picks.anchor !== null && rows.some((entry) => entry.posting_id === picks.anchor?.id)
        ? picks.anchor
        : { id: from.posting_id, base: picked };
    const a = rows.findIndex((entry) => entry.posting_id === start.id);
    const b = rows.indexOf(target);
    const next = new Set(start.base);
    for (const entry of rows.slice(Math.min(a, b), Math.max(a, b) + 1)) next.add(entry.posting_id);
    setPicks({ ids: next, anchor: start });
  };
  /* Said aloud: the count while jobs are picked, and that none are once they were. */
  const [everPicked, setEverPicked] = useState(false);
  if (pickedRows.length > 0 && !everPicked) setEverPicked(true);
  const announced =
    pickedRows.length > 0 ? `${pickedRows.length.toLocaleString()} picked` : everPicked ? "Nothing picked" : "";

  /* A job is always selected. The address follows, without a history entry a job. */
  const row = rows.find((entry) => entry.posting_id === params.lead) ?? rows[0] ?? null;
  const rowId = row?.posting_id ?? null;
  useEffect(() => {
    if (data !== null && rowId !== null && rowId !== params.lead) openLead(rowId);
  }, [data, rowId, params.lead, openLead]);

  const session = useApplySession({
    selected: params.lead,
    navList: rows,
    tokenNonce: queue.tokenNonce,
    openLead,
    setActiveId: NO_SHEET,
  });
  /* The desk always moves on to the next job after a decision, which is what a session is. */
  const { setSession, openAndFocus, noteApplyOpened } = session;
  useEffect(() => {
    setSession({ batch: null, count: 0 });
  }, [setSession]);
  const moveOn = useCallback(
    (postingId: number) => {
      // Deciding from the list keeps the cursor in the list; the list focuses the next row itself.
      const active = document.activeElement;
      if (isField(active) || active?.closest("[data-desk-list]") != null) openLead(postingId);
      else openAndFocus(postingId);
    },
    [openLead, openAndFocus],
  );
  const { act, followUp } = useRecordActions({
    push,
    selected: params.lead,
    openLead,
    setDetail: pane.setDetail,
    setActiveId: NO_SHEET,
    navList: rows,
    visible: rows,
    visibleManual: [],
    reviewFilterOn: false,
    stayOnFailure: true,
    queue,
    session: { ...session, openAndFocus: moveOn },
  });

  /* Jobs whose form was opened here: the kit asks about each until it is answered. */
  const [opened, setOpened] = useState<ReadonlySet<number>>(() => new Set());
  const noteOpened = (target: QueueRow) => {
    noteApplyOpened(target);
    setOpened((current) => new Set(current).add(target.posting_id));
  };
  const answered = (target: QueueRow) => {
    setOpened((current) => new Set([...current].filter((id) => id !== target.posting_id)));
  };

  const fail = (caught: unknown, fallback: string) => {
    push({ message: errorMessage(caught, fallback), tone: "error" });
  };

  const unlocked = useLock(DECISION_LOCK_MS);

  /* The row a write on several jobs hands the focus to. It may be on the next page of the list, so it
     waits until the row is drawn. */
  const wantRow = useRef<number | null>(null);
  useEffect(() => {
    if (wantRow.current === null) return;
    const target = document.querySelector<HTMLElement>(`[data-row-id="${String(wantRow.current)}"]`);
    if (target === null) return;
    wantRow.current = null;
    target.focus();
  });

  /** A write that sends jobs to another list. The server says which, so the queue is read again.
   *  False when the lock turned it away and nothing was started. */
  const moveJobs = (
    moving: readonly QueueRow[],
    /** Answers the job ids it really moved. */
    write: () => Promise<readonly number[]>,
    inverse: (jobIds: number[]) => Promise<unknown>,
    done: (count: number) => string,
    /** Told the next row: the caller's own control is about to leave the page, and the focus with it. */
    refocus?: (postingId: number) => void,
  ): boolean => {
    if (!unlocked()) return false;
    const leaving = new Set(moving.map((entry) => entry.posting_id));
    const at = rows.findIndex((entry) => entry.posting_id === rowId);
    const next =
      rows.slice(at + 1).find((entry) => !leaving.has(entry.posting_id)) ??
      rows.slice(0, Math.max(0, at)).reverse().find((entry) => !leaving.has(entry.posting_id));
    const settle = (present: boolean, ids: ReadonlySet<number> = leaving) => {
      setRemoved((current) => {
        const after = new Map(current);
        for (const id of ids) {
          if (present) after.delete(id);
          else after.set(id, "moved");
        }
        return after;
      });
    };
    settle(false);
    if (next !== undefined) {
      moveOn(next.posting_id);
      refocus?.(next.posting_id);
    } else if (refocus !== undefined) {
      window.setTimeout(() => document.getElementById(FILTER_INPUT_ID)?.focus(), 0);
    }
    void write()
      .then((wrote) => {
        const wroteSet = new Set(wrote);
        // Only the server knows which it wrote: what it turned back returns to the list.
        const refused = moving.filter((entry) => !wroteSet.has(entry.job_id));
        if (refused.length > 0) settle(true, new Set(refused.map((entry) => entry.posting_id)));
        refetch();
        if (wrote.length === 0) {
          push({
            message:
              moving.length === 1
                ? "Nothing moved. That job was already decided elsewhere."
                : `Nothing moved. ${refusedNote(refused)}`,
            tone: "error",
          });
          return;
        }
        push({
          message: refused.length === 0 ? done(wrote.length) : `${done(wrote.length)}. ${refusedNote(refused)}`,
          // Exactly what was written, so Undo cannot reverse what another page decided.
          undo: () => {
            void inverse([...wrote])
              .then(refetch)
              .catch((caught: unknown) => {
                fail(caught, "Could not undo that.");
              });
          },
        });
      })
      .catch((caught: unknown) => {
        settle(true);
        fail(caught, "That could not be saved. The job is back where it was.");
      });
    return true;
  };

  const decide = (what: JobAct, target: QueueRow) => {
    // Only the selected job can be acted on. A key can still reach the row of one just decided.
    if (target.posting_id !== rowId) return;
    if (what === "open-form") {
      if (openApplyUrl(target.apply_url)) noteOpened(target);
      else push({ message: `No application link for ${target.company}.`, tone: "error" });
      return;
    }
    if (!unlocked()) return;
    answered(target);
    act(target, what === "record" ? "applied" : what === "skip" ? "skipped" : "reported");
  };

  /* The letters on the list and on the job: with jobs picked, `s` skips them and the rest do nothing.
     The buttons on the job itself still act on the one current job. */
  const keyed = (what: JobAct, target: QueueRow) => {
    if (pickedRows.length === 0) decide(what, target);
    else if (what === "skip") skipPicked();
  };

  const focusNext = (postingId: number) => {
    wantRow.current = postingId;
  };
  const skipPicked = () => {
    const moving = pickedRows;
    if (moving.length === 0) return;
    const ids = moving.map((entry) => entry.job_id);
    const started = moveJobs(
      moving,
      () => skipMany(ids).then((response) => response.skipped ?? []),
      (done) => unskipMany(done),
      (count) => `Skipped ${jobs(count)}`,
      focusNext,
    );
    if (started) clearPicks();
  };

  const manualIds = new Set((data?.manual ?? []).map((entry) => entry.posting_id));
  const leaveHand = pickedRows.length > 0 && pickedRows.every((entry) => manualIds.has(entry.posting_id));
  const movePicked = () => {
    // A job already in Apply by hand is left out of a move into it, so Undo cannot take back an
    // earlier move.
    const moving = leaveHand ? pickedRows : pickedRows.filter((entry) => !manualIds.has(entry.posting_id));
    if (moving.length === 0) return;
    const ids = moving.map((entry) => entry.job_id);
    const started = moveJobs(
      moving,
      () => (leaveHand ? unmanualMany : manualMany)(ids).then((response) => response.manual ?? []),
      (done) => (leaveHand ? manualMany : unmanualMany)(done),
      (count) => (leaveHand ? `Moved ${jobs(count)} out of Apply by hand` : `Moved ${jobs(count)} to Apply by hand`),
      focusNext,
    );
    if (started) clearPicks();
  };
  const cancelPicks = () => {
    const inBar = document.activeElement?.closest('[aria-label="Picked jobs"]') != null;
    clearPicks();
    // The bar leaves with the picks, and focus must not leave with it.
    if (inBar) focusRow();
  };

  /* Saved views. */
  const deskState = { query, location: place, mode, board, hideSimilar, sort };
  const listIds = views.map((entry) => entry.id);
  const savedNames = saved.filter((entry, at) => saved.findIndex((other) => other.name === entry.name) === at);
  const inForce = savedNames.find((entry) => sameDeskView(entry.view, deskState, viewId, listIds))?.name;
  const applySaved = (name: string) => {
    const entry = savedNames.find((candidate) => candidate.name === name);
    if (entry === undefined) return;
    const held = deskFiltersOf(entry.view);
    filters.setQuery(held.query);
    filters.setLocation(held.location);
    filters.setMode(held.mode);
    filters.setBoard(held.board);
    filters.setHideSimilar(held.hideSimilar);
    filters.setSort(held.sort);
    // This screen has no control for these, so a view from the narrow page must not leave one on
    // where nothing shows it.
    filters.setMinScore("");
    filters.setApplyFirst("");
    filters.setHideThin("");
    filters.setHideUnverifiable("");
    setChosen(listOfView(entry.view, listIds));
  };
  const saveView = (name: string): boolean => {
    // Read again: another window may have saved one since this page was opened.
    const kept = store([...readSaved().filter((entry) => entry.name !== name), { name, view: deskViewOf(deskState, viewId) }]);
    if (kept) push({ message: `Saved the view ${name}` });
    return kept;
  };
  const removeView = (name: string) => {
    const before = readSaved();
    const at = before.findIndex((entry) => entry.name === name);
    const gone = before[at];
    if (gone === undefined || !store(before.filter((entry) => entry.name !== name))) return;
    push({
      message: `Deleted the view ${name}`,
      undo: () => {
        // Back where it was, unless the reader has since saved another under that name.
        const now = readSaved();
        if (now.some((entry) => entry.name === name)) return;
        store([...now.slice(0, at), gone, ...now.slice(at)]);
      },
    });
  };

  const [activeCheck, setActiveCheck] = useState<number | null>(null);
  const job = useRef<HTMLDivElement>(null);
  const kit = useRef<ApplyKitHandle>(null);
  const focusJob = () => {
    document.getElementById(PANE_ID)?.focus();
  };
  const focusRow = () => {
    document.querySelector<HTMLElement>(`[data-row-id="${String(rowId)}"]`)?.focus();
  };

  /* `/` searches and 1 to 9 copy, from anywhere but a field. Neither one writes a decision. */
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.metaKey || event.ctrlKey || event.altKey || event.repeat || isField(event.target)) return;
      if (event.key === "/") {
        event.preventDefault();
        document.getElementById(FILTER_INPUT_ID)?.focus();
      } else if (/^[1-9]$/.test(event.key)) {
        kit.current?.copyNth(Number(event.key));
      }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
    };
  }, []);

  /* The list's keys, while the cursor is on the job itself rather than on a control in it. */
  const onJobKey = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (row === null || event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === "Escape") {
      focusRow();
      return;
    }
    if (event.target !== event.currentTarget || event.repeat) return;
    const at = rows.indexOf(row);
    const step = event.key === "j" ? rows[at + 1] : event.key === "k" ? rows[at - 1] : undefined;
    if (step !== undefined) {
      openLead(step.posting_id);
      return;
    }
    const acts: Record<string, JobAct> = { o: "open-form", a: "record", s: "skip", r: "report" };
    const what = acts[event.key];
    if (what !== undefined) keyed(what, row);
  };

  const railWide = useMediaQuery("(min-width: 1700px)");

  if (loadError !== null) {
    return (
      <div role="alert" className="m-6 flex max-w-xl flex-col items-start gap-3 rounded-md border border-frame bg-surface p-6">
        <h1 className="text-lg text-fg">The jobs could not be loaded.</h1>
        <p className="text-sm text-fg-2">{loadError}</p>
        <button
          type="button"
          onClick={() => {
            setLoadError(null);
            setTokenNonce((current) => current + 1);
          }}
          className="inline-flex h-8 items-center rounded-sm bg-primary px-4 text-sm font-semibold text-on-primary hover:bg-primary-strong"
        >
          Try again
        </button>
      </div>
    );
  }
  if (data === null) {
    return (
      <p role="status" className="p-6 text-sm text-fg-2">
        Loading your jobs…
      </p>
    );
  }

  const detail = pane.shownDetail?.row.posting_id === rowId ? pane.shownDetail : null;
  const select = (id: JobViewId) => {
    setChosen(id);
    const first = views.find((entry) => entry.id === id);
    const top = first === undefined ? undefined : (ranked ? rowsForGroups(first, newestRun) : first.rows)[0];
    if (top !== undefined) openLead(top.posting_id);
  };

  const moreFor = (target: QueueRow) => {
    const items: { label: string; onSelect: () => void }[] = [];
    if (viewId === "senior") {
      items.push({
        label: "Move to Next up",
        onSelect: () => {
          moveJobs(
            [target],
            () => markNotSenior(target.posting_id).then(() => [target.job_id]),
            () => unmarkNotSenior(target.posting_id),
            () => `Not senior: ${target.title}`,
          );
        },
      });
    } else if (target.marked_not_senior === true) {
      items.push({
        label: "Move back to Senior roles",
        onSelect: () => {
          moveJobs(
            [target],
            () => unmarkNotSenior(target.posting_id).then(() => [target.job_id]),
            () => markNotSenior(target.posting_id),
            () => `Back to Senior roles: ${target.title}`,
          );
        },
      });
    }
    const byHand = (data.manual ?? []).some((entry) => entry.posting_id === target.posting_id);
    items.push({
      label: byHand ? "Move out of Apply by hand" : "Move to Apply by hand",
      onSelect: () => {
        moveJobs(
          [target],
          () => (byHand ? unmanualMany : manualMany)([target.job_id]).then((r) => r.manual ?? []),
          (ids) => (byHand ? manualMany : unmanualMany)(ids),
          () => (byHand ? `Moved back: ${target.title}` : `Moved to Apply by hand: ${target.title}`),
        );
      },
    });
    items.push(
      target.follow_up == null
        ? {
            label: `Follow up in ${String(FOLLOW_UP_DAYS)} days`,
            onSelect: () => {
              followUp(target, isoDaysFromToday(FOLLOW_UP_DAYS));
            },
          }
        : {
            label: "Clear the follow-up",
            onSelect: () => {
              followUp(target, null);
            },
          },
    );
    const sameCompany = rows.filter((entry) => entry.company === target.company);
    if (sameCompany.length > 1) {
      items.push({
        label: `Skip all ${String(sameCompany.length)} at ${target.company}`,
        onSelect: () => {
          moveJobs(
            sameCompany,
            () => skipMany(sameCompany.map((entry) => entry.job_id)).then((r) => r.skipped ?? []),
            (ids) => unskipMany(ids),
            (count) => `Skipped ${String(count)} at ${target.company}`,
          );
        },
      });
    }
    items.push({
      label: "Report a wrong reading",
      onSelect: () => {
        decide("report", target);
      },
    });
    return items;
  };

  const recorded = session.recordedState;
  const notices = (
    <div className="flex flex-col items-start gap-3 px-3 text-sm text-fg-2">
      {newCount > 0 && stashed !== null ? (
        <p role="status">
          <button
            type="button"
            className={QUIET}
            onClick={() => {
              adopt(stashed);
            }}
          >
            {`Show ${newCount.toLocaleString()} new`}
          </button>
        </p>
      ) : null}
      {recorded.kind === "ready" && recorded.today > 0 ? (
        <p>{`${recorded.today.toLocaleString()} applied today`}</p>
      ) : null}
      {data.apply_routes?.problem == null ? null : (
        <p role="alert">{`Some jobs may be in the wrong list: ${data.apply_routes.problem}`}</p>
      )}
    </div>
  );

  return (
    <div
      onKeyDownCapture={(event) => {
        // A held Enter or Space presses whatever has focus by then: a menu item it has just opened,
        // or the same button for the next job.
        if (event.repeat && (event.key === "Enter" || event.key === " ") && !isField(event.target)) {
          event.preventDefault();
          event.stopPropagation();
        }
      }}
      className="grid h-[calc(100dvh-3rem)] min-h-[36rem] grid-cols-[22.5rem_minmax(0,1fr)_23.75rem] gap-4 p-4 min-[1700px]:grid-cols-[13rem_minmax(22.5rem,38.75rem)_minmax(36rem,1fr)_minmax(24rem,35rem)] min-[2100px]:gap-6 min-[2100px]:p-6">
      {railWide ? (
        <div className="flex min-h-0 flex-col gap-8 overflow-auto">
          <JobRail
            views={views}
            current={viewId}
            onSelect={select}
            saved={savedNames.map((entry) => ({ name: entry.name, current: entry.name === inForce }))}
            onSelectSaved={applySaved}
            onRemoveSaved={removeView}
          />
          {notices}
        </div>
      ) : null}

      <div
        data-desk-list
        onKeyDown={(event) => {
          if (event.key === "Escape" && pickedRows.length > 0 && !isField(event.target)) {
            event.stopPropagation();
            cancelPicks();
          }
        }}
        className="flex min-h-0 flex-col gap-3">
        <p role="status" className="sr-only">
          {announced}
        </p>
        {railWide ? null : (
          <div className="flex items-center gap-3">
            <select
              aria-label="Job lists"
              value={viewId}
              onChange={(event) => {
                if (event.target.value.startsWith("view:")) applySaved(event.target.value.slice(5));
                else select(event.target.value as JobViewId);
              }}
              className="h-9 min-w-0 flex-1 rounded-sm border border-control bg-surface px-3 text-sm font-semibold text-fg"
            >
              {views.map((entry) => (
                <option key={entry.id} value={entry.id}>
                  {`${entry.label} (${entry.rows.length.toLocaleString()})`}
                </option>
              ))}
              {savedNames.length === 0 ? null : (
                <optgroup label="Your views">
                  {savedNames.map((entry) => (
                    <option key={entry.name} value={`view:${entry.name}`}>
                      {entry.name}
                    </option>
                  ))}
                </optgroup>
              )}
            </select>
            {notices}
          </div>
        )}
        <div className="flex min-h-0 flex-1 flex-col *:min-h-0 *:flex-1">
          <JobList
            key={viewId}
            label={view?.label ?? "Jobs"}
            rows={rows}
            groups={groups}
            factOf={factOf}
            foldedCount={(entry) => folded.get(entry.posting_id) ?? 0}
            selectedId={rowId}
            onSelect={(entry) => {
              openLead(entry.posting_id);
            }}
            onEnter={focusJob}
            onAct={keyed}
            pick={{ picked, onToggle: toggle, onRange: range }}
            toolbar={
              pickedRows.length > 0 ? (
                <PickBar
                  count={pickedRows.length}
                  morePlaces={pickedRows.reduce((sum, entry) => sum + (folded.get(entry.posting_id) ?? 0), 0)}
                  moveLabel={leaveHand ? "Move out of Apply by hand" : "Move to Apply by hand"}
                  onSkip={skipPicked}
                  onMove={movePicked}
                  onCancel={cancelPicks}
                />
              ) : (
                <DeskToolbar
                  filters={filters}
                  run={params.run}
                  onReset={filters.resetFilters}
                  onSaveView={saveView}
                />
              )
            }
            {...(NOTES[viewId] === undefined ? {} : { note: NOTES[viewId] })}
            empty={filters.activeFilters.length > 0 ? "No job matches the filters." : EMPTY[viewId]}
          />
        </div>
      </div>

      {row === null ? (
        <p className="self-start p-6 text-sm text-fg-2">No job to show.</p>
      ) : (
        <ErrorBoundary
          title="This job could not be drawn."
          hint="The list still works. Pick another job."
          action="Draw it again"
          resetKeys={[rowId, detail]}
        >
          <div
            id={PANE_ID}
            ref={job}
            tabIndex={-1}
            onKeyDown={onJobKey}
            className="min-h-0 rounded-md focus:outline-none focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg"
          >
            <JobPanel
              key={rowId}
              row={row}
              detail={detail}
              error={pane.shownError}
              onRetry={pane.retryDetail}
              banner={viewId === "senior" ? null : jobBanner(row)}
              recording={false}
              onAct={(what) => {
                // The link opens the form itself; a second open here would be a second tab.
                if (what === "open-form") noteOpened(row);
                else decide(what, row);
              }}
              more={moreFor(row)}
              activeCheck={activeCheck}
              onActiveCheck={setActiveCheck}
            />
          </div>
          <div className="flex min-h-0 flex-col gap-4 min-[2100px]:gap-6">
            <div className="max-h-[50%] flex-none overflow-auto">
              <ChecksPanel
                key={rowId}
                row={row}
                detail={detail}
                activeCheck={activeCheck}
                onActiveCheck={setActiveCheck}
                onShowMark={(index) => {
                  setActiveCheck(index);
                  job.current
                    ?.querySelector(`[data-marks~="${String(index)}"]`)
                    ?.scrollIntoView({ block: "center" });
                }}
                onWrong={() => {
                  void disputeRejection(row.posting_id)
                    .then(() => {
                      push({
                        message: `Noted as wrong: ${row.title}`,
                        undo: () => {
                          void undisputeRejection(row.posting_id).catch((caught: unknown) => {
                            fail(caught, "Could not undo that.");
                          });
                        },
                      });
                    })
                    .catch((caught: unknown) => {
                      fail(caught, "That could not be saved.");
                    });
                }}
              />
            </div>
            <div className="min-h-0">
              <ApplyKitPanel
                ref={kit}
                row={row}
                answers={pane.answers}
                answersError={pane.answersError}
                canReveal={data.meta?.reveal_supported ?? true}
                onReveal={() => {
                  void revealFolder(row.posting_id)
                    .then((response) => {
                      if (!response.ok) push({ message: response.reason ?? "Could not open the folder.", tone: "error" });
                    })
                    .catch((caught: unknown) => {
                      fail(caught, "Could not open the folder.");
                    });
                }}
                onCopied={NO_SHEET}
                onCopyFailed={() => {
                  push({ message: "Could not copy that.", tone: "error" });
                }}
                askSent={opened.has(row.posting_id)}
                recording={false}
                onSent={() => {
                  decide("record", row);
                }}
                onNotSent={() => {
                  answered(row);
                  focusJob(); // the button that had focus goes with the question
                }}
              />
            </div>
          </div>
        </ErrorBoundary>
      )}
    </div>
  );
}
