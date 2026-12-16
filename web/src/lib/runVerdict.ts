import type { RunFunnel, RunSummary } from "../api/types";
import { formatTimestamp } from "./format";

/*
 * One plain verdict per run, computed here once and read by the page and by its strip of nights, so
 * the two cannot disagree. The rule that matters: a run that finished but lost boards, or let a
 * judge batch fail open, never reads as plain "Worked", and a run whose funnel is missing reads
 * "Unknown", never clean.
 */
export type VerdictKind = "worked" | "gaps" | "failed" | "running" | "did_not_run" | "unknown";

/** What the funnel record is, from the page's point of view. */
export type FunnelView = RunFunnel | "loading" | "absent" | "unusable" | "failed";

/** Owner number: a newest run that finished longer ago than this is "Did not run". */
export const DID_NOT_RUN_HOURS = 36;

export const VERDICT_LABEL: Record<VerdictKind, string> = {
  worked: "Worked",
  gaps: "Worked, with gaps",
  failed: "Failed",
  running: "Running",
  did_not_run: "Did not run",
  unknown: "Unknown",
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

function plural(n: number, one: string, many: string): string {
  return `${n.toLocaleString()} ${n === 1 ? one : many}`;
}

/** Whether a stored funnel says the run lost anything. Pure, and tolerant of an older artifact. */
function gaps(run: RunSummary, funnel: RunFunnel) {
  const boardsFailed = run.boards_failed ?? funnel.scan?.boards_failed ?? null;
  const attempted = run.boards_attempted ?? funnel.scan?.boards_attempted ?? null;
  const failedOpen = funnel.gate?.failed_open_batches ?? 0;
  return {
    boardsFailed: boardsFailed ?? 0,
    attempted,
    failedOpen,
    errors: funnel.errors.length,
    reconciles: funnel.reconciles,
  };
}

export function runVerdict(input: {
  run: RunSummary;
  funnel: FunnelView;
  /** True for the newest run in the list: only it can be "Did not run". */
  newest: boolean;
  now: Date;
}): Verdict {
  const { run, funnel, newest, now } = input;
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
  if (typeof funnel === "string") {
    return {
      kind: "unknown",
      label: VERDICT_LABEL.unknown,
      detail:
        funnel === "loading"
          ? `Reading run ${String(run.id)}.`
          : funnel === "failed"
            ? `Run ${String(run.id)} finished ${finished ?? ""}, but its details could not be loaded.`
            : `Run ${String(run.id)} finished ${finished ?? ""}, but it has no usable funnel, so there is no telling whether it worked.`,
      todo: [],
    };
  }
  const g = gaps(run, funnel);
  const parts: string[] = [];
  const todo: Verdict["todo"] = [];
  if (g.boardsFailed > 0) {
    parts.push(
      g.attempted === null
        ? plural(g.boardsFailed, "board failed", "boards failed")
        : `${g.boardsFailed.toLocaleString()} of ${g.attempted.toLocaleString()} boards failed`,
    );
    todo.push({ text: "Check the boards that failed.", target: "boards" });
  }
  if (g.failedOpen > 0) {
    parts.push(plural(g.failedOpen, "judge batch skipped its review", "judge batches skipped their review"));
    todo.push({ text: "See which jobs went out without a review.", target: "judge" });
  }
  if (g.errors > 0) {
    parts.push(plural(g.errors, "error recorded", "errors recorded"));
    todo.push({ text: "Read what the run recorded.", target: null });
  }
  if (!g.reconciles) {
    parts.push("its counts do not add up");
    todo.push({ text: "Look at the steps that do not add up.", target: "path" });
  }
  if (parts.length > 0) {
    const text = parts.join("; ");
    return {
      kind: "gaps",
      label: VERDICT_LABEL.gaps,
      detail: `Run ${String(run.id)} finished ${finished ?? ""}. ${text.charAt(0).toUpperCase()}${text.slice(1)}.`,
      todo,
    };
  }
  const hours = run.finished === null ? 0 : (now.getTime() - Date.parse(run.finished)) / 3_600_000;
  if (newest && Number.isFinite(hours) && hours > DID_NOT_RUN_HOURS) {
    return {
      kind: "did_not_run",
      label: VERDICT_LABEL.did_not_run,
      detail: `No run finished in the last ${String(DID_NOT_RUN_HOURS)} hours. The newest ended ${finished ?? ""}.`,
      todo: [{ text: "Start a run when you are ready.", target: null }],
    };
  }
  return {
    kind: "worked",
    label: VERDICT_LABEL.worked,
    detail: `Run ${String(run.id)} finished ${finished ?? ""}${
      run.leads == null ? "." : ` and delivered ${plural(run.leads, "job", "jobs")}.`
    }`,
    todo: [],
  };
}

/** A night's word from the summary alone, which is all the strip has for runs it did not open. */
export function nightKind(run: RunSummary): VerdictKind {
  if (run.finished === null) return "running";
  if (run.status === "failed") return "failed";
  if (run.boards_failed == null) return "unknown";
  return run.boards_failed > 0 ? "gaps" : "worked";
}
