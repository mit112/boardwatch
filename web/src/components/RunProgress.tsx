import { useEffect, useState } from "react";

import { getRunStatus } from "../api/client";
import type { RunStatusActive, RunStatusDoc } from "../api/types";
import { formatCount, formatTimestamp } from "../lib/format";
import { formatSpan, runStatusView, type RunStatusView, secondsSince } from "../lib/runStatus";

/*
 * T287: the run that is going now — its stage, how far along, and how long that stage has left at
 * its own pace — read from the file the pipeline rewrites as it goes. Shown only while a run is
 * live, or when one stopped without saying it ended; a finished run is the funnel's to show.
 *
 * Checked every 15 s while a run is live and every minute otherwise, so a run that starts later is
 * picked up. A failed check is silence, like the health strip: the page below says when the API
 * itself is down. No live region: a counter that moves every 15 s would talk over the page.
 */

const LIVE_MS = 15_000;
const IDLE_MS = 60_000;

function StageBar({ stage }: { stage: RunStatusActive }) {
  const left =
    stage.remaining_seconds === null ? null : `about ${formatSpan(stage.remaining_seconds)} left`;
  return (
    <li className="flex flex-col gap-1.5">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5 text-sm">
        <span className="text-fg">{stage.stage}</span>
        <span className="tabular-nums text-fg-2">
          {formatCount(stage.done)} / {formatCount(stage.total)}
        </span>
        {stage.item === null ? null : <span className="text-fg-2">{stage.item}</span>}
        <span className="text-fg-2">
          {formatSpan(stage.elapsed_seconds)} so far{left === null ? "" : ` · ${left}`}
        </span>
      </div>
      {stage.total > 0 ? (
        <div
          role="progressbar"
          aria-label={`${stage.stage} progress`}
          aria-valuemin={0}
          aria-valuemax={stage.total}
          aria-valuenow={Math.min(stage.done, stage.total)}
          className="h-2 overflow-hidden rounded-full border border-control bg-surface-2"
        >
          <div
            className="h-full bg-accent"
            style={{ width: `${String(Math.min(100, (100 * stage.done) / stage.total))}%` }}
          />
        </div>
      ) : null}
    </li>
  );
}

function Stages({ status }: { status: RunStatusDoc }) {
  if (status.stages.length === 0) return null;
  return (
    <div className="flex flex-col gap-1">
      <h3 className="label-micro text-fg-3">Finished stages</h3>
      <ol className="flex flex-wrap gap-x-4 gap-y-0.5 text-sm text-fg-2">
        {status.stages.map((stage, index) => (
          <li key={`${stage.name}:${String(index)}`}>
            {stage.name} <span className="tabular-nums">{formatSpan(stage.seconds)}</span>
          </li>
        ))}
      </ol>
    </div>
  );
}

function runName(status: RunStatusDoc): string {
  return status.run_id === null ? "A run" : `Run ${String(status.run_id)}`;
}

export function RunProgress() {
  const [view, setView] = useState<RunStatusView | null>(null);
  const [now, setNow] = useState(() => new Date());
  const live = view?.kind === "running";

  useEffect(() => {
    let current = true;
    const check = () => {
      void Promise.resolve()
        .then(() => getRunStatus())
        .then((response) => {
          if (!current) return;
          setView(runStatusView(response));
          setNow(new Date());
        })
        .catch(() => {
          /* Advice, not a page failure. */
        });
    };
    check();
    const timer = window.setInterval(check, live ? LIVE_MS : IDLE_MS);
    return () => {
      current = false;
      window.clearInterval(timer);
    };
  }, [live]);

  if (view === null || view.kind === "none" || view.kind === "ended") return null;

  if (view.kind === "unreadable") {
    return (
      <section aria-label="Run in progress" className="rounded-md bg-surface p-4">
        <h2 className="text-base text-fg">Run in progress</h2>
        <p className="mt-1 text-sm text-fg-2">
          The live run status could not be read, so whether a run is going is unknown. {view.reason}
        </p>
      </section>
    );
  }

  const { status } = view;
  const started = formatTimestamp(status.started_at);
  if (view.kind === "stopped") {
    const last = status.stages.at(-1)?.name;
    return (
      <section
        aria-label="Run in progress"
        className="flex flex-col gap-3 rounded-md border border-warn bg-surface p-4"
      >
        <div>
          <h2 className="text-base text-fg">
            <span className="text-warn">Stopped:</span> {runName(status)} did not finish
          </h2>
          <p className="mt-1 text-sm text-fg-2">
            It started {started}, and its process ended without recording an end.{" "}
            {last === undefined
              ? "No stage had finished."
              : `The last stage it finished was ${last}.`}{" "}
            Last update {formatTimestamp(status.updated_at)}.
          </p>
        </div>
        <Stages status={status} />
      </section>
    );
  }

  const elapsed = secondsSince(status.started_at, now);
  return (
    <section aria-label="Run in progress" className="flex flex-col gap-3 rounded-md bg-surface p-4">
      <div>
        <h2 className="text-base text-fg">Run in progress</h2>
        <p className="mt-1 text-sm text-fg-2">
          {runName(status)} started {started}
          {elapsed === null ? "" : ` · ${formatSpan(elapsed)} so far`}. Times left are each stage's
          own pace so far.
        </p>
      </div>
      {status.active.length === 0 ? (
        <p className="text-sm text-fg-2">
          Between counted stages{status.stages.length > 0 ? `; last finished: ${status.stages.at(-1)?.name ?? ""}` : ""}.
        </p>
      ) : (
        <ul className="flex flex-col gap-3">
          {status.active.map((stage) => (
            <StageBar key={stage.stage} stage={stage} />
          ))}
        </ul>
      )}
      <Stages status={status} />
    </section>
  );
}
