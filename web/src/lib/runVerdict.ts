import type { RunFunnel, RunSummary } from "../api/types";
import { formatTimestamp } from "./format";

/*
 * One plain verdict per run, computed here once and read by the page and by its strip of nights, so
 * the two cannot disagree. The rule that matters: a run that finished but lost boards, or let a
 * judge batch fail open, never reads as plain "Worked", and a run whose details are missing reads
 * "Not known", never clean.
 */
export type VerdictKind = "worked" | "usual" | "gaps" | "failed" | "running" | "did_not_run" | "unknown";

/** What the funnel record is, from the page's point of view. */
export type FunnelView = RunFunnel | "loading" | "absent" | "unusable" | "failed";

/** Owner number: a newest run that finished longer ago than this is "Did not run". */
export const DID_NOT_RUN_HOURS = 36;

export const VERDICT_LABEL: Record<VerdictKind, string> = {
  worked: "Worked",
  usual: "Worked, with the usual gaps",
  gaps: "Worked, with gaps",
  failed: "Failed",
  running: "Running",
  did_not_run: "Did not run",
  unknown: "Not known",
};

/** The drill-down a to-do points at. */
export type TodoTarget = "boards" | "judge" | "path";

export interface Verdict {
  kind: VerdictKind;
  label: string;
  /** One or two plain sentences under the label. */
  detail: string;
  /** What to do, each with the question that shows the evidence. Empty means "Nothing to do". */
  todo: { text: string; target: TodoTarget | null }[];
}

/** How many earlier runs of the same sort say what is usual. */
const USUAL_OF = 5;

/**
 * How many boards fail on a run like this one: the median of the last few earlier runs of the same
 * sort (a nightly is not compared with a daytime scan), the lower middle one of an even number. Null when none of them recorded a count.
 * Some boards fail on every run, and a page that asks for a check every day is a page nobody reads.
 */
export function usualFailed(run: RunSummary, runs: readonly RunSummary[]): number | null {
  const alike = runs.filter(
      (other) =>
        other.id !== run.id &&
        // A run still going, or one that broke off, has not counted its boards.
        other.finished !== null &&
        other.status !== "failed" &&
        other.kind === run.kind &&
        other.incremental === run.incremental &&
        (other.boards_attempted ?? 0) > 0 &&
        other.boards_failed != null,
    );
  const earlier = alike.filter((other) => other.id < run.id);
  // The oldest rows of the list have nothing before them here; the later ones say as well what is usual.
  const counts = (earlier.length > 0 ? earlier : alike)
    .sort((a, b) => b.id - a.id)
    .slice(0, USUAL_OF)
    .map((other) => other.boards_failed as number)
    .sort((a, b) => a - b);
  return counts[Math.floor((counts.length - 1) / 2)] ?? null;
}

/** No more than a tenth above what is usual; where a tenth is under five boards, up to five more, but
 *  never over twice the usual. Where no board usually fails, one is news. */
function isUsual(failed: number, usual: number | null): boolean {
  return usual !== null && failed <= usual + Math.max(usual / 10, Math.min(5, usual));
}

/** A delivery or an upkeep run reads no boards, so it has no failed ones to know about. */
function readNoBoards(run: RunSummary): boolean {
  return run.boards_attempted === 0;
}

function plural(n: number, one: string, many: string): string {
  return `${n.toLocaleString()} ${n === 1 ? one : many}`;
}

/** An upkeep run's `leads` are the résumés it made, not jobs it brought. Null for any other run, and
 *  for an upkeep run that made none. */
export function resumesMade(run: RunSummary): string | null {
  const made = run.kind === "maintenance" ? (run.leads ?? 0) : 0;
  return made > 0 ? plural(made, "résumé", "résumés") : null;
}

/** Whether a stored funnel says the run lost anything. Pure, and tolerant of an older artifact. */
function gaps(run: RunSummary, funnel: RunFunnel) {
  const boardsFailed = run.boards_failed ?? funnel.scan?.boards_failed ?? null;
  const attempted = run.boards_attempted ?? funnel.scan?.boards_attempted ?? null;
  // A run that read no boards has no failed-board count to lose; any other run with none recorded
  // says nothing about whether boards failed, which is not the same as none.
  const boardsFailedKnown = boardsFailed !== null || readNoBoards(run) || funnel.scan?.ran === false;
  const failedOpen = funnel.gate?.failed_open_batches ?? 0;
  return {
    boardsFailed: boardsFailed ?? 0,
    boardsFailedKnown,
    attempted,
    failedOpen,
    // A source that answered nothing all run. The run says so itself, as a flag and not as a note.
    silent: funnel.lanes.filter((lane) => lane.is_silent_outage).map((lane) => lane.name),
    reconciles: funnel.reconciles,
  };
}

/** Whether this sort of run writes a details file. A scan and an upkeep run never do, so a missing
 *  one says nothing about them. */
export function keepsDetails(run: RunSummary): boolean {
  return run.kind !== "scan" && run.kind !== "maintenance";
}

/** The run the page opens on: the newest that delivers. A nightly run can leave an upkeep run of its
 *  own behind it, which would otherwise stand where last night belongs. */
export function newestNight(runs: readonly RunSummary[]): RunSummary | null {
  return runs.find(keepsDetails) ?? runs[0] ?? null;
}

/** A run that keeps no details, judged on its own row alone. */
function ownWords(run: RunSummary, finished: string, usual: number | null): Verdict {
  const ended = `Run ${String(run.id)} finished ${finished}`;
  if (run.kind === "maintenance") {
    const made = resumesMade(run);
    const did = made === null ? " and delivers nothing." : `. It made ${made} and brought no new jobs.`;
    return { kind: "worked", label: "Finished", detail: `${ended}. Upkeep reads no boards${did}`, todo: [] };
  }
  const kind = nightKind(run, usual);
  const failed = run.boards_failed;
  return {
    kind,
    label: VERDICT_LABEL[kind],
    detail:
      failed == null
        ? `${ended}, but how many boards failed was not recorded.`
        : `${ended}. ${failed.toLocaleString()} of ${count(run.boards_attempted)} boards failed${kind === "usual" ? ", about as many as usual" : ""}.`,
    todo: [],
  };
}

const count = (value: number | null | undefined): string => (value == null ? "an unknown number of" : value.toLocaleString());

export function runVerdict(input: {
  run: RunSummary;
  funnel: FunnelView;
  /** True for the newest run in the list: only it can be "Did not run". */
  newest: boolean;
  /** From `usualFailed`. Null or absent: nothing to compare with, so any failed board is news. */
  usual?: number | null;
  now: Date;
}): Verdict {
  const { run, funnel, newest, now, usual = null } = input;
  const finished = run.finished === null ? null : formatTimestamp(run.finished);
  if (run.finished === null) {
    return {
      kind: "running",
      label: VERDICT_LABEL.running,
      detail: `Run ${String(run.id)} started ${formatTimestamp(run.started)} and has not finished.`,
      todo: [],
    };
  }
  const reason = typeof funnel === "object" ? funnel.fatal : null;
  if (run.status === "failed" || reason != null) {
    return {
      kind: "failed",
      label: VERDICT_LABEL.failed,
      detail: `Run ${String(run.id)} ended with an error.`,
      todo: [{ text: "Read what the run recorded.", target: null }],
    };
  }
  if (funnel === "absent" && (run.kind === "scan" || run.kind === "maintenance")) {
    return ownWords(run, finished ?? "", usual);
  }
  if (typeof funnel === "string") {
    return {
      kind: "unknown",
      label: VERDICT_LABEL.unknown,
      detail:
        funnel === "loading"
          ? `Reading run ${String(run.id)}.`
          : funnel === "failed"
            ? `Run ${String(run.id)} finished ${finished ?? ""}, but its details could not be loaded.`
            : `Run ${String(run.id)} finished ${finished ?? ""}, but its details are missing or cannot be read, so there is no telling whether it worked.`,
      todo: [],
    };
  }
  const g = gaps(run, funnel);
  const routine = g.boardsFailed > 0 && isUsual(g.boardsFailed, usual);
  /* What the run wrote down (`errors` on the wire) is its log: a dead job withheld, a board that fails
     every night, a check put off. Its length says nothing about how the run went, so it is
     never judged here. The page shows the notes, with their number, under the verdict. */
  const parts: string[] = [];
  const todo: Verdict["todo"] = [];
  if (g.boardsFailed > 0) {
    parts.push(
      g.attempted === null
        ? plural(g.boardsFailed, "board failed", "boards failed")
        : `${g.boardsFailed.toLocaleString()} of ${g.attempted.toLocaleString()} boards failed${routine ? ", about as many as usual" : ""}`,
    );
    if (!routine) todo.push({ text: "Check the boards that failed.", target: "boards" });
  }
  if (g.failedOpen > 0) {
    parts.push(plural(g.failedOpen, "batch of jobs was not reviewed", "batches of jobs were not reviewed"));
    todo.push({ text: "See what was not reviewed.", target: "judge" });
  }
  if (g.silent.length > 0) {
    parts.push(`${g.silent.join(", ")} brought nothing`);
    todo.push({ text: "See the source that brought nothing.", target: "path" });
  }
  if (!g.reconciles) {
    parts.push("its counts do not add up");
    todo.push({ text: "See the steps that do not add up.", target: "path" });
  }
  const hours = run.finished === null ? 0 : (now.getTime() - Date.parse(run.finished)) / 3_600_000;
  const stale = newest && Number.isFinite(hours) && hours > DID_NOT_RUN_HOURS;
  // The usual gaps alone do not outrank a night that never came.
  if (parts.length > 0 && !(stale && routine && parts.length === 1)) {
    const text = parts.join("; ");
    const kind = routine && parts.length === 1 ? "usual" : "gaps";
    return {
      kind,
      label: VERDICT_LABEL[kind],
      detail: `Run ${String(run.id)} finished ${finished ?? ""}. ${text.charAt(0).toUpperCase()}${text.slice(1)}.`,
      todo,
    };
  }
  if (stale) {
    return {
      kind: "did_not_run",
      label: VERDICT_LABEL.did_not_run,
      detail: `No run finished in the last ${String(DID_NOT_RUN_HOURS)} hours. The newest ended ${finished ?? ""}.`,
      todo: [{ text: "Start a run when you are ready.", target: null }],
    };
  }
  if (!g.boardsFailedKnown) {
    return {
      kind: "unknown",
      label: VERDICT_LABEL.unknown,
      detail: `Run ${String(run.id)} finished ${finished ?? ""}, but how many boards failed was not recorded, so there is no telling whether it worked cleanly.`,
      todo: [],
    };
  }
  const made = resumesMade(run);
  return {
    kind: "worked",
    label: VERDICT_LABEL.worked,
    detail: `Run ${String(run.id)} finished ${finished ?? ""}${
      made !== null
        ? ` and made ${made}. It brought no new jobs.`
        : run.leads == null
          ? "."
          : ` and delivered ${plural(run.leads, "job", "jobs")}.`
    }`,
    todo: [],
  };
}

/** A night's word from the summary alone, which is all the strip has for runs it did not open. */
export function nightKind(run: RunSummary, usual: number | null): VerdictKind {
  if (run.finished === null) return "running";
  if (run.status === "failed") return "failed";
  if (run.boards_failed == null) return readNoBoards(run) ? "worked" : "unknown";
  if (run.boards_failed === 0) return "worked";
  return isUsual(run.boards_failed, usual) ? "usual" : "gaps";
}
