import { useCallback, useMemo, useRef, useState } from "react";
import type { Dispatch, SetStateAction } from "react";

import {
  clearFollowUp,
  manualMany,
  markApplied,
  markSkipped,
  report,
  setFollowUp,
  skipMany,
  unapply,
  unmanualMany,
  unreport,
  unskip,
  unskipMany,
} from "../api/client";
import type { FollowUpResponse, QueueDetail, QueueRow } from "../api/types";
import type { Selection } from "../components/QueueTable";
import { FILTER_INPUT_ID } from "../components/QueueToolbar";
import { errorMessage } from "../lib/errorMessage";
import type { ApplySession } from "./useApplySession";
import type { QueueData, Removal } from "./useQueueData";
import type { ToastRequest } from "./useToasts";

const COLLAPSE_MS = 200;

/**
 * After a job is recorded, a further record is refused for this long. The write is irreversible
 * enough to be worth a guard that costs nothing to a deliberate click — nobody reads a job and
 * decides in half a second — and that a held key or a double click cannot get past: the workspace
 * has already moved to the NEXT job, so a repeat would otherwise record that one unseen.
 */
const RECORD_LOCK_MS = 600;

/*
 * The three bulk writes. Each is ONE request for the whole selection and its undo is the inverse,
 * also one request. Every client call is made inside a closure, never captured at module load, so
 * a test that mocks the client without the manual pair still loads this page. `wrote` and `refused` are normalised here because the two batch routes name
 * their acted-on key after the action (`skipped`, `manual`), and `?? []` because a server older
 * than a field must degrade to "nothing here" rather than throw (D-360).
 */
type BulkAction = "skip" | "manual" | "unmanual";
type BulkResult = { wrote: number[]; refused: number[] };
const BULK: Record<
  BulkAction,
  {
    write: (jobIds: number[]) => Promise<BulkResult>;
    inverse: (jobIds: number[]) => Promise<unknown>;
    done: string;
    undoFailed: string;
  }
> = {
  skip: {
    write: (jobIds) =>
      skipMany(jobIds).then((r) => ({ wrote: r.skipped ?? [], refused: r.failed ?? [] })),
    inverse: (jobIds) => unskipMany(jobIds),
    done: "Skipped",
    undoFailed: "Could not un-skip those leads.",
  },
  manual: {
    write: (jobIds) =>
      manualMany(jobIds).then((r) => ({ wrote: r.manual ?? [], refused: r.failed ?? [] })),
    inverse: (jobIds) => unmanualMany(jobIds),
    done: "Moved to Apply by hand:",
    undoFailed: "Could not move those jobs back.",
  },
  unmanual: {
    write: (jobIds) =>
      unmanualMany(jobIds).then((r) => ({ wrote: r.manual ?? [], refused: r.failed ?? [] })),
    inverse: (jobIds) => manualMany(jobIds),
    done: "Moved back to your lists:",
    undoFailed: "Could not move those jobs to Apply by hand again.",
  },
};

/** What the record-actions hook reads from the rest of the page. */
export interface RecordActionsInput {
  push: (request: ToastRequest) => void;
  /** The open posting from the URL, or `null`. */
  selected: number | null;
  openLead: (postingId: number | null) => void;
  setDetail: Dispatch<SetStateAction<QueueDetail | null>>;
  setActiveId: (postingId: number | null) => void;
  /** THE VISIBLE ORDER, which the successor rule walks. */
  navList: readonly QueueRow[];
  visible: readonly QueueRow[];
  visibleManual: readonly QueueRow[];
  reviewFilterOn: boolean;
  /** After a failed write, leave the reader on the job they have moved on to. The job is back on
   *  the list and the message names it; opening it would put it under keys meant for another. */
  stayOnFailure?: boolean;
  queue: Pick<QueueData, "data" | "setData" | "setRemoved" | "refetch">;
  session: Pick<
    ApplySession,
    | "sessionRef"
    | "setSession"
    | "setSessionEnd"
    | "setRecordedPanel"
    | "recordedPanelRef"
    | "setReturnPrompt"
    | "pendingApplyRef"
    | "setConfirmed"
    | "openAndFocus"
  >;
}

export interface RecordActions {
  /** Rows mid-collapse, by posting id. */
  collapsing: ReadonlySet<number>;
  /** Record applied, skip or report one job, with the lock, the collapse and the undo. */
  act: (row: QueueRow, kind: Removal) => void;
  followUp: (row: QueueRow, next: string | null) => void;
  moveSelected: (action: BulkAction) => void;
  selection: Selection;
  clearSelection: () => void;
  /** The selection, intersected with what the apply table is showing. */
  markedRows: readonly QueueRow[];
  /** Posting ids of the jobs the owner moved to Apply by hand. */
  manualIds: ReadonlySet<number>;
  companyRows: (row: QueueRow) => QueueRow[];
  selectCompany: (row: QueueRow) => void;
}

export function useRecordActions({
  push,
  selected,
  openLead,
  setDetail,
  setActiveId,
  navList,
  visible,
  visibleManual,
  reviewFilterOn,
  stayOnFailure = false,
  queue,
  session,
}: RecordActionsInput): RecordActions {
  const { data, setData, setRemoved, refetch } = queue;
  const {
    sessionRef,
    setSession,
    setSessionEnd,
    setRecordedPanel,
    recordedPanelRef,
    setReturnPrompt,
    pendingApplyRef,
    setConfirmed,
    openAndFocus,
  } = session;
  const [collapsing, setCollapsing] = useState<Set<number>>(new Set());
  /*
   * The bulk selection, by `posting_id` so it keys the same way `removed`, `collapsing` and the
   * roving stop do. PER PAGE and never persisted: `useSessionState` is for "what am I looking
   * for", and a selection is "what am I about to do" — restoring one after a reload would offer a
   * Skip over rows the reader last looked at yesterday. A route change unmounts this component,
   * which is what clears it.
   */
  const [marked, setMarked] = useState<ReadonlySet<number>>(() => new Set());
  const recordLock = useRef(0);

  const restore = useCallback((postingId: number) => {
    setCollapsing((current) => {
      const next = new Set(current);
      next.delete(postingId);
      return next;
    });
    setRemoved((current) => {
      const next = new Map(current);
      next.delete(postingId);
      return next;
    });
  }, [setRemoved]);

  /*
   * The optimistic half of a follow-up, applied to BOTH copies of the row: the one in the lane
   * and the one the open pane is rendering. They are two objects for one lead, so patching only
   * `data` would leave the pane's date input showing the old value until the next fetch.
   *
   * A follow-up removes nothing, so there is no `removed`/`collapsing` dance here and no
   * successor to focus: the row stays exactly where it is and gains a chip.
   */
  const applyFollowUp = useCallback((postingId: number, value: string | null) => {
    const patch = (row: QueueRow): QueueRow =>
      row.posting_id === postingId ? { ...row, follow_up: value } : row;
    setData((current) =>
      current === null
        ? current
        : {
            ...current,
            rows: current.rows.map(patch),
            review: current.review.map(patch),
            ...(current.manual === undefined ? {} : { manual: current.manual.map(patch) }),
          },
    );
    setDetail((current) =>
      current === null || current.row.posting_id !== postingId
        ? current
        : { ...current, row: patch(current.row) },
    );
  }, [setData, setDetail]);

  /*
   * Pin a follow-up date, or clear one. The undo restores the PREVIOUS value through the same
   * two routes rather than a local repaint, so a toast that says it put the old date back has
   * actually written it — the rule `unapply` established for the applied toast.
   */
  const followUp = useCallback(
    (row: QueueRow, next: string | null) => {
      const previous = row.follow_up ?? null;
      if (previous === next) return;
      applyFollowUp(row.posting_id, next);
      const write = (value: string | null): Promise<FollowUpResponse> =>
        value === null ? clearFollowUp(row.posting_id) : setFollowUp(row.posting_id, value);
      void write(next)
        .then((response) => {
          /*
           * Reconciled against the ECHO, which is what `FollowUpResponse.follow_up` is for: the
           * value sent and the value stored are the same string only while the route's parser
           * stays strict, and a page that keeps showing what it sent is a page that disagrees
           * with the store until the next fetch.
           *
           * `== null`, never `=== null`: a server older than the echo omits the key, and the
           * optimistic value is the better answer there than blanking a date that was written.
           */
          const stored = response.follow_up == null ? next : response.follow_up;
          if (stored !== next) applyFollowUp(row.posting_id, stored);
          push({
            message:
              stored === null
                ? `Cleared the follow-up on ${row.company} — ${row.title}`
                : `Follow up on ${row.company} — ${row.title} on ${stored}`,
            undo: () => {
              applyFollowUp(row.posting_id, previous);
              void write(previous).catch((caught: unknown) => {
                applyFollowUp(row.posting_id, stored);
                push({
                  message: errorMessage(caught, "Could not undo that follow-up."),
                  tone: "error",
                });
              });
            },
          });
        })
        .catch((caught: unknown) => {
          applyFollowUp(row.posting_id, previous);
          push({
            message: errorMessage(caught, "The write failed and the date was restored."),
            tone: "error",
          });
        });
    },
    [applyFollowUp, push],
  );

  const act = useCallback(
    (row: QueueRow, kind: Removal) => {
      /* The second record inside the lock is refused outright. See `RECORD_LOCK_MS`. */
      if (kind === "applied") {
        if (Date.now() < recordLock.current) return;
        recordLock.current = Date.now() + RECORD_LOCK_MS;
      }
      // Whatever was decided about this lead answers the question the prompt would have asked.
      if (pendingApplyRef.current?.row.posting_id === row.posting_id) pendingApplyRef.current = null;
      setReturnPrompt((current) => (current?.posting_id === row.posting_id ? null : current));

      /*
       * Where to go next, in the VISIBLE order. `forward` is strictly the job below this one: an
       * apply session walks down the list and never turns back, and when there is nothing below it
       * says so rather than quietly picking something else. `successor` is the older rule for the
       * cursor — the job below, or above at the end of a list — and still decides where focus
       * lands when the workspace is not involved.
       */
      const index = navList.findIndex((candidate) => candidate.posting_id === row.posting_id);
      const forward = index === -1 ? undefined : navList[index + 1];
      const successor = index === -1 ? undefined : (navList[index + 1] ?? navList[index - 1]);

      const openedHere = selected === row.posting_id;
      const live = sessionRef.current;
      /* In a session, finishing a job in the open workspace moves the workspace on. */
      const advance = openedHere && live !== null;
      /* Outside one, recording says what happened and offers the next step. */
      const showPanel = openedHere && live === null && kind === "applied";

      /*
       * Set when the write FAILED. The write can be refused on either side of the collapse timer
       * below — a dead connection answers in microseconds — and a restore that runs first would
       * be undone by the timer removing the row a moment later, leaving a job gone from the list
       * after the page had said it was back. Whoever runs second honours this.
       */
      let reverted = false;

      /*
       * Taking the application back. The toast's Undo and the recorded panel's Undo are this one
       * function, so a second press of either — the toast outlives the panel — finds the work done
       * and changes nothing: no second session decrement, no pull back to the job.
       */
      let withdrawn = false;
      const withdraw = () => {
        void unapply(row.posting_id)
          .then(() => {
            if (withdrawn) return;
            withdrawn = true;
            restore(row.posting_id);
            setConfirmed((current) => {
              const next = new Map(current);
              next.delete(row.posting_id);
              return next;
            });
            const now = sessionRef.current;
            if (now !== null) setSession({ ...now, count: Math.max(0, now.count - 1) });
            setRecordedPanel((panel) => (panel?.row.posting_id === row.posting_id ? null : panel));
            setSessionEnd(null);
            // Put the reader back on the job they just took back — but only when the workspace
            // had moved on from it (this also gives focus back when the panel's own Undo button
            // unmounts). An undo from the list's own key leaves the reader where they are:
            // stealing focus from whatever they are doing now would be worse than the row quietly
            // coming back.
            if (advance || (showPanel && recordedPanelRef.current?.row.posting_id === row.posting_id)) {
              openAndFocus(row.posting_id);
            }
          })
          .catch((caught: unknown) => {
            push({
              message: errorMessage(caught, "Could not withdraw that application."),
              tone: "error",
            });
          });
      };

      // Optimistic: the row collapses to zero height, then leaves the list.
      setCollapsing((current) => new Set(current).add(row.posting_id));
      window.setTimeout(() => {
        if (reverted) return;
        setRemoved((current) => new Map(current).set(row.posting_id, kind));
        setCollapsing((current) => {
          const next = new Set(current);
          next.delete(row.posting_id);
          return next;
        });
        // The workspace has taken the cursor (or is about to put up its own panel): do not drag
        // it back onto a list row.
        if (advance || showPanel) return;
        if (successor === undefined) {
          // Nothing left to move to — a filtered-down list whose last lead was just acted on.
          // Without this the focused row unmounts and focus falls to `<body>`, which strands a
          // keyboard reader at the top of the document with no way back but Tab. `activeId` is
          // cleared too: leaving it pointing at a deleted posting makes the roving stop resolve
          // to a row that no longer exists.
          setActiveId(null);
          document.getElementById(FILTER_INPUT_ID)?.focus();
          return;
        }
        setActiveId(successor.posting_id);
        document
          .querySelector<HTMLElement>(`[data-row-id="${String(successor.posting_id)}"]`)
          ?.focus();
      }, COLLAPSE_MS);

      if (openedHere) {
        if (advance) {
          if (forward === undefined) {
            openLead(null);
            setSessionEnd("end-of-list");
          } else {
            setActiveId(forward.posting_id);
            openAndFocus(forward.posting_id);
          }
        } else if (showPanel) {
          // `pending`: the panel must not say "recorded" until the write has been answered.
          setRecordedPanel({ row, nextId: forward?.posting_id ?? null, pending: true, undo: withdraw });
        } else {
          openLead(null);
        }
      }

      const call =
        kind === "applied" ? markApplied : kind === "skipped" ? markSkipped : report;
      void call(row.posting_id)
        .then((response) => {
          if (kind === "applied" && response.outcome === "unchanged") {
            // Recorded before this press, in another tab or by an import. Nothing was written, so
            // there is nothing to count, and an Undo here would withdraw that earlier record.
            setRecordedPanel((panel) => (panel?.row.posting_id === row.posting_id ? null : panel));
            push({ message: `Already recorded for ${row.company}. Nothing changed.` });
            return;
          }
          if (kind === "skipped") {
            push({
              message: `Skipped ${row.company} — ${row.title}`,
              undo: () => {
                void unskip(row.posting_id)
                  .then(() => {
                    restore(row.posting_id);
                  })
                  .catch((caught: unknown) => {
                    push({
                      message: errorMessage(caught, "Could not un-skip that lead."),
                      tone: "error",
                    });
                  });
              },
            });
            return;
          }
          if (kind === "reported") {
            push({
              message: `Reported ${row.company} — ${row.title} for review. It is held out of the queue until investigated.`,
              undo: () => {
                void unreport(row.posting_id)
                  .then(() => {
                    restore(row.posting_id);
                  })
                  .catch((caught: unknown) => {
                    push({
                      message: errorMessage(caught, "Could not un-report that lead."),
                      tone: "error",
                    });
                  });
              },
            });
            return;
          }

          /*
           * The write LANDED. Only now does anything count it: the progress figure, the session's
           * tally and the batch check all move here, after the server's yes, so a failed write
           * can never leave a number that is higher than the truth.
           */
          setConfirmed((current) => new Map(current).set(row.posting_id, new Date().toISOString()));
          const during = sessionRef.current;
          if (during !== null) {
            const next = { ...during, count: during.count + 1 };
            setSession(next);
            if (next.batch !== null && next.count >= next.batch) {
              openLead(null);
              setSessionEnd("batch");
            }
          }
          push({
            /*
             * Says what happened, in the past tense, and what Undo does: it withdraws the
             * application record and only then puts the row back — the same write-then-restore
             * order as skip and report, so a failed withdrawal leaves the row out rather than
             * showing a job the store still counts as applied.
             */
            message: `Application recorded for ${row.company}.`,
            undo: withdraw,
          });
          // The panel may now say what happened: the store has answered.
          setRecordedPanel((panel) =>
            panel?.row.posting_id === row.posting_id ? { ...panel, pending: false } : panel,
          );
        })
        .catch((caught: unknown) => {
          reverted = true;
          restore(row.posting_id);
          setRecordedPanel((panel) => (panel?.row.posting_id === row.posting_id ? null : panel));
          setSessionEnd(null);
          // The workspace moved on before the write answered; take the reader back to the job the
          // failure is about, so what went wrong and what to do are in the same place.
          if ((advance || showPanel) && !stayOnFailure) openAndFocus(row.posting_id);
          push({
            message:
              kind === "applied"
                ? `Could not record the application for ${row.company} — nothing was saved, and the job is back on your list. Try again in a moment.`
                : errorMessage(caught, "The write failed and the row was restored."),
            tone: "error",
          });
        });
    },
    [
      push,
      restore,
      selected,
      openLead,
      openAndFocus,
      navList,
      setSession,
      sessionRef,
      pendingApplyRef,
      recordedPanelRef,
      setReturnPrompt,
      setSessionEnd,
      setRecordedPanel,
      setConfirmed,
      setActiveId,
      setRemoved,
      stayOnFailure,
    ],
  );

  /*
   * The selection, INTERSECTED with what the apply table is currently showing. `marked` is a set
   * of ids, and a row can leave the list under it — the filter text changes, a facet goes on, a
   * poll refreshes. Taking the intersection is what makes "N selected" and "Skip N" describe the
   * rows the reader can see, rather than a count that includes leads behind a filter they have
   * since turned on.
   */
  /* What can be selected: the apply lane's jobs and the moved ones. A review job is held for a look. */
  const selectable = useMemo(
    () => (reviewFilterOn ? [] : [...visible, ...visibleManual]),
    [reviewFilterOn, visible, visibleManual],
  );
  const manualIds = useMemo(
    () => new Set((data?.manual ?? []).map((row) => row.posting_id)),
    [data],
  );
  const markedRows = useMemo(
    () => selectable.filter((row) => marked.has(row.posting_id)),
    [selectable, marked],
  );

  const selection: Selection = useMemo(
    () => ({
      marked,
      onMark: (postingId) => {
        setMarked((current) => {
          const next = new Set(current);
          if (!next.delete(postingId)) next.add(postingId);
          return next;
        });
      },
      onMarkMany: (postingIds, on) => {
        setMarked((current) => {
          const next = new Set(current);
          for (const id of postingIds) {
            if (on) next.add(id);
            else next.delete(id);
          }
          return next;
        });
      },
    }),
    [marked],
  );

  const clearSelection = useCallback(() => {
    setMarked(new Set());
  }, []);

  /* The apply-lane rows listed at a row's company — the ones `c` and the pane's button select. */
  const companyRows = useCallback(
    (row: QueueRow) => {
      const company = row.company.trim().toLowerCase();
      return visible.filter((candidate) => candidate.company.trim().toLowerCase() === company);
    },
    [visible],
  );
  const selectCompany = useCallback(
    (row: QueueRow) => {
      selection.onMarkMany(
        companyRows(row).map((candidate) => candidate.posting_id),
        true,
      );
    },
    [companyRows, selection],
  );

  /*
   * Bulk skip, and the bulk move to or from Apply by hand: ONE write for the whole selection and
   * ONE for its undo. One function for all three, parametrised by `BULK`, so the optimistic
   * collapse, the refused-id restore and the focus hand-off cannot drift apart between them.
   *
   * The optimistic shape is `act`'s, applied to a block — collapse, then remove after the
   * animation — so a bulk skip looks like N single skips that happened at once rather than a new
   * kind of event. What it CANNOT share with `act` is the write: the point of this ticket is that
   * 40 rows are 40 `mark_job_skipped` calls inside one transaction, not 40 requests.
   *
   * The call is keyed on `job_id` because skip state is, server-side. `byJob` is how a `failed`
   * id from the response gets back to the row that has to be restored.
   */

  const moveSelected = useCallback((action: BulkAction) => {
    const spec = BULK[action];
    const moving = action !== "skip";
    // A job already moved is left out of a move: Undo reverses this batch, and must not take back
    // a move the owner made earlier.
    const acting =
      action === "manual" ? markedRows.filter((row) => !manualIds.has(row.posting_id)) : markedRows;
    if (acting.length === 0) return;
    const postingIds = acting.map((row) => row.posting_id);
    const jobIds = acting.map((row) => row.job_id);
    const byJob = new Map(acting.map((row) => [row.job_id, row.posting_id]));
    const leaving = new Set(postingIds);

    /*
     * Where the cursor lands. The Skip button is IN the bulk bar, and the bar unmounts the moment
     * the selection is spent — so without this, focus falls to `<body>` and a reader who triaged
     * by keyboard is back at the top of the document. The first surviving row below the block,
     * else the last surviving row, else the filter box.
     */
    const surviving = selectable.filter((row) => !leaving.has(row.posting_id));
    const lastLeaving = Math.max(
      ...postingIds.map((id) => selectable.findIndex((row) => row.posting_id === id)),
    );
    const successor =
      selectable.slice(lastLeaving + 1).find((row) => !leaving.has(row.posting_id)) ??
      surviving[surviving.length - 1];

    clearSelection();
    setCollapsing((current) => {
      const next = new Set(current);
      for (const id of postingIds) next.add(id);
      return next;
    });
    /*
     * `leaving`, not `postingIds` — and it is MUTABLE on purpose. The write can resolve on either
     * side of this timer: an immediate answer lands first, a slow one lands after. So the two
     * closures share one set, the response deletes from it whatever the server refused, and the
     * removal below marks only what is still in it. Reading `postingIds` here instead would let a
     * fast `failed` restore be immediately re-removed by this very callback.
     */
    let collapsed: () => void = () => undefined;
    const collapsedDone = new Promise<void>((resolve) => {
      collapsed = resolve;
    });
    window.setTimeout(() => {
      setRemoved((current) => {
        const next = new Map(current);
        for (const id of leaving) next.set(id, moving ? "moved" : "skipped");
        return next;
      });
      setCollapsing((current) => {
        const next = new Set(current);
        for (const id of postingIds) next.delete(id);
        return next;
      });
      collapsed();
      if (successor === undefined) {
        setActiveId(null);
        document.getElementById(FILTER_INPUT_ID)?.focus();
        return;
      }
      setActiveId(successor.posting_id);
      document
        .querySelector<HTMLElement>(`[data-row-id="${String(successor.posting_id)}"]`)
        ?.focus();
    }, COLLAPSE_MS);
    if (selected !== null && leaving.has(selected)) openLead(null);

    void spec
      .write(jobIds)
      .then(({ wrote, refused }) => {
        // Only the server knows which ids it actually wrote, and the optimistic removal covered
        // the whole selection — so anything it refused comes straight back into the list.
        for (const jobId of refused) {
          const postingId = byJob.get(jobId);
          if (postingId === undefined) continue;
          leaving.delete(postingId);
          restore(postingId);
        }
        const message =
          refused.length === 0
            ? `${spec.done} ${String(wrote.length)}`
            : `${spec.done} ${String(wrote.length)}, ${String(refused.length)} failed`;
        // Before the early return: when another window had moved every one of them already, this call
        // wrote none, and they are in the other list all the same.
        if (moving) void collapsedDone.then(refetch);
        if (wrote.length === 0) {
          push({ message, tone: "error" });
          return;
        }
        push({
          message,
          // The undo covers the ids the server WROTE and no others: offering to un-skip an id it
          // refused would report a reversal of something that never happened.
          undo: () => {
            void spec
              .inverse(wrote)
              .then(() => {
                if (moving) {
                  refetch();
                  return;
                }
                for (const jobId of wrote) {
                  const postingId = byJob.get(jobId);
                  if (postingId !== undefined) restore(postingId);
                }
              })
              .catch((caught: unknown) => {
                push({
                  message: errorMessage(caught, spec.undoFailed),
                  tone: "error",
                });
              });
          },
        });
      })
      .catch((caught: unknown) => {
        leaving.clear();
        for (const id of postingIds) restore(id);
        push({
          message: errorMessage(caught, "The write failed and the rows were restored."),
          tone: "error",
        });
      });
  }, [
    markedRows,
    manualIds,
    selectable,
    clearSelection,
    selected,
    openLead,
    push,
    restore,
    refetch,
    setActiveId,
    setRemoved,
  ]);

  return {
    collapsing,
    act,
    followUp,
    moveSelected,
    selection,
    clearSelection,
    markedRows,
    manualIds,
    companyRows,
    selectCompany,
  };
}
