import { useCallback, useEffect, useRef } from "react";

import {
  clearFollowUp,
  markApplied,
  markSkipped,
  report,
  setFollowUp,
  unapply,
  unreport,
  unskip,
} from "../api/client";
import type { FollowUpResponse, QueueRow } from "../api/types";
import { errorMessage } from "../lib/errorMessage";
import type { QueueData, Removal } from "./useQueueData";
import type { ToastRequest } from "./useToasts";

/** A second decision this soon was aimed at the job that has just left: the next one takes its
 *  place under the same button and the same key, and nobody has read it yet. */
const DECISION_LOCK_MS = 600;

export type Decision = Exclude<Removal, "moved">;

export interface RecordActionsInput {
  push: (request: ToastRequest) => void;
  /** Called as a change starts. What it answers says how the change ended, with its Undo: so the last
   *  change is the last one STARTED, whichever answer comes first. */
  begin: () => (request: ToastRequest) => void;
  queue: Pick<QueueData, "data" | "setData" | "setRemoved" | "refetch" | "startWrite">;
  /** The server has recorded, or taken back, an application. */
  onRecorded: (postingId: number, recorded: boolean) => void;
  /** These jobs are on the lists again: the reader undid the decision, or it could not be saved. */
  onBack: (rows: readonly QueueRow[], why: "undo" | "failed") => void;
}

/** One write over several jobs, and how to take it back. */
export interface Move {
  rows: readonly QueueRow[];
  /** Where the jobs go: off every list, or to another one, which only the server can name. */
  kind: "skipped" | "moved";
  /** Answers the job ids it really wrote. */
  write: () => Promise<readonly number[]>;
  /** Answers the job ids it could not take back: decided elsewhere since, or closed. */
  inverse: (jobIds: number[]) => Promise<readonly number[]>;
  done: (count: number) => string;
}

export interface RecordActions {
  /** Record, skip or report one job. False when the lock turned it away and nothing started. */
  act: (row: QueueRow, kind: Decision) => boolean;
  move: (move: Move) => boolean;
  followUp: (row: QueueRow, next: string | null) => void;
}

const jobs = (count: number): string => `${count.toLocaleString()} ${count === 1 ? "job" : "jobs"}`;
const short = (text: string): string => (text.length > 40 ? `${text.slice(0, 39)}…` : text);
/** The first three by name, so the reader knows which. */
const namesOf = (rows: readonly QueueRow[]): string => {
  const names = rows.slice(0, 3).map((row) => short(row.title)).join(", ");
  const rest = rows.length - 3;
  return `${names}${rest > 0 ? ` and ${rest.toLocaleString()} more` : ""}`;
};
const refusedNote = (refused: readonly QueueRow[]): string => `${jobs(refused.length)} already decided elsewhere: ${namesOf(refused)}.`;

const ACTS: Record<
  Decision,
  { write: (id: number) => Promise<unknown>; inverse: (id: number) => Promise<unknown>; undoFailed: string }
> = {
  applied: { write: (id) => markApplied(id), inverse: (id) => unapply(id), undoFailed: "Could not withdraw that application." },
  skipped: { write: (id) => markSkipped(id), inverse: (id) => unskip(id), undoFailed: "Could not un-skip that job." },
  reported: { write: (id) => report(id), inverse: (id) => unreport(id), undoFailed: "Could not un-report that job." },
};

export function useRecordActions({ push, begin, queue, onRecorded, onBack }: RecordActionsInput): RecordActions {
  const { data, setData, setRemoved, refetch, startWrite } = queue;
  const lockedUntil = useRef(0);
  const unlocked = useCallback(() => {
    const now = Date.now();
    if (now < lockedUntil.current) return false;
    lockedUntil.current = now + DECISION_LOCK_MS;
    return true;
  }, []);

  /* Undo runs long after the render that made it, so it reads the lists as they are now. */
  const latest = useRef(data);
  useEffect(() => {
    latest.current = data;
  }, [data]);

  const fail = useCallback(
    (caught: unknown, fallback: string) => {
      push({ message: errorMessage(caught, fallback), tone: "error" });
    },
    [push],
  );

  const takeOff = useCallback(
    (rows: readonly QueueRow[], kind: Removal) => {
      setRemoved((current) => new Map([...current, ...rows.map((row) => [row.posting_id, kind] as const)]));
    },
    [setRemoved],
  );
  const putBack = useCallback(
    (rows: readonly QueueRow[]) => {
      setRemoved((current) => {
        const next = new Map(current);
        for (const row of rows) next.delete(row.posting_id);
        return next;
      });
      // The lists were read again since: they no longer hold these jobs, so uncovering is not enough.
      const lists = latest.current;
      const here = new Set(
        lists === null ? [] : [...lists.rows, ...lists.review, ...(lists.manual ?? [])].map((row) => row.posting_id),
      );
      if (rows.some((row) => !here.has(row.posting_id))) refetch();
    },
    [setRemoved, refetch],
  );

  const act = useCallback(
    (row: QueueRow, kind: Decision) => {
      if (!unlocked()) return false;
      const { write, inverse, undoFailed } = ACTS[kind];
      const say = begin();
      takeOff([row], kind);
      const wrote = startWrite();

      // The toast's Undo and the `z` key are one function, so a second press finds the work done.
      let undone = false;
      const undo = () => {
        if (undone) return;
        undone = true;
        const landed = startWrite();
        void inverse(row.posting_id)
          .then(() => {
            landed();
            if (kind === "applied") onRecorded(row.posting_id, false);
            putBack([row]);
            onBack([row], "undo");
          })
          .catch((caught: unknown) => {
            landed();
            undone = false;
            fail(caught, undoFailed);
          });
      };

      void write(row.posting_id)
        .then((response) => {
          wrote();
          if (kind === "applied") {
            if ((response as { outcome?: string }).outcome === "unchanged") {
              // Recorded before this press, in another tab or by an import: there is nothing to
              // count, and an Undo here would withdraw that earlier record.
              say({ message: `Already recorded for ${row.company}. Nothing changed.` });
              return;
            }
            // Counted only now, after the server's yes.
            onRecorded(row.posting_id, true);
          }
          const said = { applied: "Applied", skipped: "Skipped", reported: "Reported" }[kind];
          say({ message: `${said}: ${row.title}, ${row.company}`, undo });
        })
        .catch((caught: unknown) => {
          wrote();
          putBack([row]);
          onBack([row], "failed");
          if (kind === "applied") {
            say({
              message: `Could not record the application for ${row.company}. Nothing was saved, and the job is back in your jobs. Try again in a moment.`,
              tone: "error",
            });
          } else say({ message: errorMessage(caught, "That could not be saved. The job is back in your jobs."), tone: "error" });
        });
      return true;
    },
    [unlocked, begin, takeOff, putBack, startWrite, fail, onRecorded, onBack],
  );

  const move = useCallback(
    ({ rows, kind, write, inverse, done }: Move) => {
      if (rows.length === 0 || !unlocked()) return false;
      const say = begin();
      takeOff(rows, kind);
      const wrote = startWrite();
      void write()
        .then((ids) => {
          wrote();
          const written = new Set(ids);
          // Only the server knows which it wrote: what it turned back returns to the list.
          const refused = rows.filter((row) => !written.has(row.job_id));
          if (refused.length > 0) {
            putBack(refused);
            onBack(refused, "failed");
          }
          if (kind === "moved" || refused.length > 0) refetch();
          if (ids.length === 0) {
            say({
              message: rows.length === 1 ? "Nothing moved. That job was already decided elsewhere." : `Nothing moved. ${refusedNote(refused)}`,
              tone: "error",
            });
            return;
          }
          const moved = rows.filter((row) => written.has(row.job_id));
          let undone = false;
          say({
            message: refused.length === 0 ? done(ids.length) : `${done(ids.length)}. ${refusedNote(refused)}`,
            // Exactly what was written, so Undo cannot reverse what another page decided.
            undo: () => {
              if (undone) return;
              undone = true;
              const landed = startWrite();
              void inverse([...ids])
                .then((stuckIds) => {
                  landed();
                  const stuck = moved.filter((row) => stuckIds.includes(row.job_id));
                  const back = moved.filter((row) => !stuckIds.includes(row.job_id));
                  if (back.length > 0) {
                    putBack(back);
                    onBack(back, "undo");
                  }
                  if (stuck.length > 0) {
                    push({
                      message: `Could not bring back ${jobs(stuck.length)}, decided elsewhere or closed since: ${namesOf(stuck)}.`,
                      tone: "error",
                    });
                  }
                  if (kind === "moved") refetch();
                })
                .catch((caught: unknown) => {
                  landed();
                  undone = false;
                  fail(caught, "Could not undo that.");
                });
            },
          });
        })
        .catch((caught: unknown) => {
          wrote();
          putBack(rows);
          onBack(rows, "failed");
          say({ message: errorMessage(caught, "That could not be saved. The jobs are back where they were."), tone: "error" });
        });
      return true;
    },
    [unlocked, takeOff, putBack, startWrite, refetch, begin, push, fail, onBack],
  );

  /*
   * A follow-up moves no job, so there is nothing to take off. The Undo writes the earlier date back
   * through the same routes, so a message that says it is back has written it.
   */
  const followUp = useCallback(
    (row: QueueRow, next: string | null) => {
      const previous = row.follow_up ?? null;
      if (previous === next) return;
      const show = (value: string | null) => {
        const patch = (entry: QueueRow): QueueRow =>
          entry.posting_id === row.posting_id ? { ...entry, follow_up: value } : entry;
        setData((current) =>
          current === null
            ? current
            : {
                ...current,
                rows: current.rows.map(patch),
                review: current.review.map(patch),
                manual: (current.manual ?? []).map(patch),
              },
        );
      };
      const write = (value: string | null): Promise<FollowUpResponse> => {
        const landed = startWrite();
        return (value === null ? clearFollowUp(row.posting_id) : setFollowUp(row.posting_id, value)).finally(landed);
      };
      const say = begin();
      show(next);
      void write(next)
        .then((response) => {
          // The echo is what was stored; `== null` because a server older than it omits the key.
          const stored = response.follow_up == null ? next : response.follow_up;
          if (stored !== next) show(stored);
          say({
            message:
              stored === null ? `No follow-up on ${row.title}` : `Follow up on ${stored}: ${row.title}, ${row.company}`,
            undo: () => {
              show(previous);
              void write(previous).catch((caught: unknown) => {
                show(stored);
                fail(caught, "Could not undo that follow-up.");
              });
            },
          });
        })
        .catch((caught: unknown) => {
          show(previous);
          say({ message: errorMessage(caught, "That could not be saved, and the date is as it was."), tone: "error" });
        });
    },
    [setData, startWrite, begin, fail],
  );

  return { act, move, followUp };
}
