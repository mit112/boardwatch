import { useEffect, useState } from "react";

import { getCompanions, getRuns } from "../api/client";
import { type HealthCell, pipelineHealth, type Tone, worstTone } from "../lib/pipelineHealth";

/*
 * One quiet sentence in the top bar, linking to Runs. It says more only for what is not fine: the
 * last nightly run, the last intraday pass or a companion's last status (T293). The reason is always in words; the colour only repeats it.
 *
 * Checked on load and every minute. A failed check is silence, like `StaleViewerBanner`: the
 * pages below already say when the API itself is down.
 */

const CHECK_MS = 60_000;

const DOT: Record<Tone, string> = {
  green: "bg-fg-3",
  amber: "bg-warn",
  red: "bg-bad",
};

const WORD: Record<Tone, string> = { green: "OK", amber: "Stale", red: "Failed" };

export function PipelineHealthStrip() {
  const [cells, setCells] = useState<HealthCell[] | null>(null);

  useEffect(() => {
    let live = true;
    const check = () => {
      void Promise.resolve()
        .then(() => Promise.all([getRuns(), getCompanions()]))
        .then(([runs, companions]) => {
          if (live) setCells(pipelineHealth(runs.runs, companions.companions, new Date()));
        })
        .catch(() => {
          /* Advice, not a page failure. */
        });
    };
    check();
    const timer = window.setInterval(check, CHECK_MS);
    return () => {
      live = false;
      window.clearInterval(timer);
    };
  }, []);

  if (cells === null) return null;
  const tone = worstTone(cells);
  // Quiet when all is fine; the cells that are not fine are named, with the reason in words.
  const speaking = cells.filter((cell) => cell.tone !== "green");
  return (
    <section aria-label="Pipeline health" data-tone={tone} className="min-w-0 text-sm text-fg-2">
      <a
        href="#/runs"
        className="flex min-w-0 items-center gap-x-4 rounded-sm hover:text-fg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg"
      >
        {speaking.length === 0 ? (
          <span className="truncate">Runs are on time</span>
        ) : (
          speaking.map((cell) => (
            <span
              key={cell.label}
              data-tone={cell.tone}
              title={`${cell.label}: ${cell.text}`}
              className="flex min-w-0 items-center gap-1.5"
            >
              <span aria-hidden="true" className={`size-2 shrink-0 rounded-full ${DOT[cell.tone]}`} />
              <span className="truncate">
                <span className="sr-only">{WORD[cell.tone]}. </span>
                <span className="font-medium text-fg">{cell.label}:</span> {cell.text}
              </span>
            </span>
          ))
        )}
      </a>
    </section>
  );
}
