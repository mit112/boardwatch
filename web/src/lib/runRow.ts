import type { RowFact } from "../components/desk/contracts";
import type { ListItem } from "../components/desk/RecordList";
import type { RunSummary } from "../api/types";
import { resumesMade, type VerdictKind } from "./runVerdict";

/*
 * One run as a row of the list: the day in words, which sort of run it was, when it ended and how
 * long it took, and how many jobs it delivered. The fact is blank for a run that worked or lost no
 * more than it usually does, because most did.
 */

const DAY: Intl.DateTimeFormatOptions = { weekday: "short", month: "short", day: "numeric" };
const CLOCK: Intl.DateTimeFormatOptions = { hour: "2-digit", minute: "2-digit" };

function parse(iso: string | null): Date | null {
  if (iso === null) return null;
  const when = new Date(iso);
  return Number.isNaN(when.getTime()) ? null : when;
}

function span(minutes: number): string {
  if (minutes < 1) return "under 1 min";
  const whole = Math.round(minutes);
  return whole < 60 ? `${String(whole)} min` : `${String(Math.floor(whole / 60))} h ${String(whole % 60)} min`;
}

const FACT: Partial<Record<VerdictKind, RowFact>> = {
  gaps: { text: "Worked with gaps", tone: "plain" },
  failed: { text: "Failed", tone: "blocker" },
  running: { text: "Running", tone: "plain" },
  unknown: { text: "Not known", tone: "plain" },
  did_not_run: { text: "Did not run", tone: "plain" },
};

/** Which sort of run it was. Missing on an older server. */
function sort(run: RunSummary): string | null {
  if (run.kind === "maintenance") return "Upkeep";
  if (run.kind === "scan") return run.incremental === true ? "Daytime scan" : "Scan";
  if (run.kind === "delivery") return run.incremental === true ? "Daytime delivery" : "Full run";
  return null;
}

export function runRow(run: RunSummary, kind: VerdictKind): ListItem {
  const finished = parse(run.finished);
  const started = parse(run.started);
  const day = finished ?? started;
  let meta = "Time not recorded";
  if (run.finished === null) {
    if (started !== null) meta = `Started ${started.toLocaleTimeString(undefined, CLOCK)}`;
  } else if (finished !== null) {
    meta = finished.toLocaleTimeString(undefined, CLOCK);
    if (started !== null) meta += ` · ${span((finished.getTime() - started.getTime()) / 60_000)}`;
  }
  const what = sort(run);
  return {
    id: run.id,
    title: day === null ? `Run ${String(run.id)}` : day.toLocaleDateString(undefined, DAY),
    meta: what === null ? meta : `${what} · ${meta}`,
    // A scan and an upkeep run deliver nothing by design: "0 jobs" would read as a failure.
    when:
      resumesMade(run) ??
      (run.leads == null || (run.leads === 0 && (run.kind === "scan" || run.kind === "maintenance"))
        ? ""
        : `${run.leads.toLocaleString()} ${run.leads === 1 ? "job" : "jobs"}`),
    fact: FACT[kind] ?? null,
  };
}
