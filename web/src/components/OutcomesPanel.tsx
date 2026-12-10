import { useEffect, useId, useState } from "react";

import { getOutcomes } from "../api/client";
import type { OutcomeRate, Outcomes } from "../api/types";
import { FastRejections } from "./FastRejections";

/*
 * T399: does the score predict employer answers? T398's report (`stats outcomes`, the same
 * `outcomes_report`) as a table per segment. Below the rate floor a cell shows k of n and no
 * percentage, because the server sends no rate there; no chart until n can carry one.
 */

const RATES = [
  ["responded", "Responded"],
  ["interviewed", "Interviewed"],
  ["offer", "Offer"],
] as const;

// One decimal, as T398's headline: two intervals that do not overlap must not print as touching.
const percent = new Intl.NumberFormat(undefined, {
  style: "percent",
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});

function sentence(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function rateCell(r: OutcomeRate): string {
  if (r.n === 0) return "—";
  if (r.rate === null || r.ci === null) return `${r.k.toLocaleString()} of ${r.n.toLocaleString()}`;
  const [lo, hi] = r.ci;
  // Each end is a whole percentage: a locale that puts the sign first (tr: %16,8) would read a
  // shared trailing sign as belonging to the upper end only.
  return `${percent.format(r.rate)} (${percent.format(lo)}–${percent.format(hi)})`;
}

/** `refresh` is any value that changes when the applied list reloads: a status change moves an
 * application out of flight, so the panel re-reads on each change. */
export function OutcomesPanel({ refresh }: { refresh?: unknown }) {
  const [data, setData] = useState<Outcomes | null>(null);
  const [failed, setFailed] = useState(false);
  const [chosen, setChosen] = useState<string | null>(null);
  const selectId = useId();

  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getOutcomes())
      .then((d) => {
        if (live) {
          setData(d);
          setFailed(false);
        }
      })
      .catch(() => {
        if (live) setFailed(true);
      });
    return () => {
      live = false;
    };
  }, [refresh]);

  if (failed) {
    return (
      <section aria-label="Outcomes" className="rounded-md bg-surface p-4 text-sm text-fg-2">
        Outcomes could not be loaded.
      </section>
    );
  }
  if (data === null) return null;

  const heading = <h3 className="text-base text-fg">Outcomes: does the score predict answers?</h3>;
  if (data.applications === 0) {
    return (
      <section aria-label="Outcomes" className="rounded-md bg-surface p-4">
        {heading}
        <p className="mt-1 max-w-[70ch] text-sm text-fg-2">
          {data.withdrawn_left_out > 0
            ? `No application is recorded as applied now. ${data.withdrawn_left_out.toLocaleString()} withdrawn ${data.withdrawn_left_out === 1 ? "is" : "are"} left out of this report.`
            : "No application is recorded as applied yet. Once you mark one applied, whether the employer answered is counted here, by score band and other segments."}
        </p>
      </section>
    );
  }

  const dimensions = Object.keys(data.segments);
  const dimension = chosen ?? dimensions[0] ?? "";
  const rows = data.segments[dimension] ?? [];
  const rules = data.rules;
  const d = data.days_to_answer;
  const median = d.median_days === null ? "—" : d.median_days.toFixed(1);

  return (
    <section aria-label="Outcomes" className="rounded-md bg-surface p-4">
      {heading}
      <p className="mt-1 max-w-[70ch] text-sm text-fg">{data.headline.text}</p>
      <p className="mt-1 max-w-[70ch] text-sm text-fg-2">
        {`In flight: ${data.in_flight.toLocaleString()} (no answer yet, under ${String(rules.no_response_after_days)} days old; in no rate). ${data.resolved.toLocaleString()} resolved of ${data.applications.toLocaleString()} applications.`}
      </p>
      <p className="mt-1 max-w-[70ch] text-sm text-fg-2">
        {`Median days to an answer: ${median} (n = ${d.n.toLocaleString()}). Left out: ${d.still_waiting.toLocaleString()} still waiting, ${d.catch_up_excluded.toLocaleString()} same-day ${d.catch_up_excluded === 1 ? "entry" : "entries"} recorded late, ${d.timing_unknown.toLocaleString()} with no submission time.`}
      </p>
      {data.no_snapshot > 0 ? (
        <p className="mt-1 max-w-[70ch] text-sm text-fg-2">
          {`${data.no_snapshot.toLocaleString()} ${data.no_snapshot === 1 ? "has" : "have"} no record of what was sent, so ${data.no_snapshot === 1 ? "it sits" : "they sit"} in the segment "unknown".`}
        </p>
      ) : null}

      <div className="mt-3 flex items-center gap-2">
        <label htmlFor={selectId} className="text-sm text-fg-2">
          Segment by
        </label>
        <select
          id={selectId}
          value={dimension}
          onChange={(e) => {
            setChosen(e.target.value);
          }}
          className="min-h-11 rounded-sm border border-control bg-surface px-2 text-sm text-fg"
        >
          {dimensions.map((name) => (
            <option key={name} value={name}>
              {sentence(name)}
            </option>
          ))}
        </select>
      </div>
      <div
        className="overflow-x-auto"
        tabIndex={0}
        role="region"
        aria-label={`Outcomes by ${dimension} (scrollable)`}
      >
        <table className="mt-3 text-sm" aria-label={`Outcomes by ${dimension}`}>
          <thead className="text-fg-3">
            <tr>
              <th scope="col" className="pr-6 text-left font-normal">
                {sentence(dimension)}
              </th>
              <th scope="col" className="pr-6 text-right font-normal">
                Resolved
              </th>
              <th scope="col" className="pr-6 text-right font-normal">
                In flight
              </th>
              {RATES.map(([key, label]) => (
                <th key={key} scope="col" className="pr-6 text-right font-normal last:pr-0">
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="text-fg">
            {rows.map((row) => (
              <tr key={row.segment}>
                <th scope="row" className="pr-6 text-left font-normal">
                  {row.segment}
                </th>
                <td className="pr-6 text-right tabular-nums">{row.resolved.toLocaleString()}</td>
                <td className="pr-6 text-right tabular-nums">{row.in_flight.toLocaleString()}</td>
                {RATES.map(([key]) => (
                  <td key={key} className="pr-6 text-right whitespace-nowrap tabular-nums last:pr-0">
                    {rateCell(row[key])}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-2 max-w-[70ch] text-xs text-fg-3">
        {`Under ${String(rules.rate_floor)} resolved applications a cell shows k of n, not a rate; — means none is resolved yet. Each rate's range is its Wilson 95% interval. Two segments differ only when each has ${String(rules.compare_floor)} resolved and the ranges do not overlap.`}
      </p>
      <FastRejections refresh={refresh} />
    </section>
  );
}
