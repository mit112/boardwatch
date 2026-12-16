import { useEffect, useId, useState } from "react";

import { getOutcomes } from "../api/client";
import type { OutcomeRate, Outcomes } from "../api/types";
import { Panel } from "./desk/DeskFrame";
import { FastRejections } from "./FastRejections";
import { Explain, Lead, TextTable } from "./PanelParts";

/*
 * T399: answers to the applications, as a table per group. T398's report (`stats outcomes`, the
 * same `outcomes_report`). Below the rate floor a cell shows "3 of 8" and no percentage, because
 * the server sends no rate there; no chart until n can carry one. The caveats are in the closed
 * "How this is counted"; the rejected-within-two-days list is its own panel beside this one.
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

/** The group names as the page says them; the server's own key stays the key. */
function groupName(dimension: string): string {
  return dimension === "score band" ? "Score" : sentence(dimension);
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
 * application out of "no answer yet", so the panel re-reads on each change. */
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

  // The rejected-within-two-days panel is its own frame, drawn beside this one.
  const fast = <FastRejections refresh={refresh} />;
  if (failed) {
    return (
      <>
        <Panel title="Answers">
          <Lead>Answers could not be loaded.</Lead>
        </Panel>
        {fast}
      </>
    );
  }
  if (data === null) return fast;

  if (data.applications === 0) {
    return (
      <>
        <Panel title="Answers">
          <Lead>
            {data.withdrawn_left_out > 0
              ? "No application is recorded as applied now."
              : "No application is recorded as applied yet."}
          </Lead>
          {data.withdrawn_left_out > 0 ? (
            <Explain>
              <p>
                {`${data.withdrawn_left_out.toLocaleString()} withdrawn ${data.withdrawn_left_out === 1 ? "is" : "are"} left out of this report.`}
              </p>
            </Explain>
          ) : null}
        </Panel>
        {fast}
      </>
    );
  }

  const dimensions = Object.keys(data.segments);
  const dimension = chosen ?? dimensions[0] ?? "";
  const rows = data.segments[dimension] ?? [];
  const rules = data.rules;
  const d = data.days_to_answer;
  const median = d.median_days === null ? "—" : d.median_days.toFixed(1);
  const group = groupName(dimension);

  return (
    <>
      <div className="min-w-0 min-[1400px]:col-span-2">
      <Panel
        title="Answers"
        end={
          d.median_days === null ? null : (
            <p className="text-sm text-fg-2 tabular-nums">{`Median ${median} days to an answer`}</p>
          )
        }
      >
        <Lead>
          {data.in_flight === 0
            ? "Every application has an answer or is old enough to count."
            : `${data.in_flight.toLocaleString()} ${data.in_flight === 1 ? "has" : "have"} no answer yet and ${data.in_flight === 1 ? "is" : "are"} not counted.`}
        </Lead>
        {dimensions.length < 2 ? null : (
          <div className="flex items-center gap-3">
            <label htmlFor={selectId} className="text-xs text-fg-3">
              Group by
            </label>
            <select
              id={selectId}
              value={dimension}
              onChange={(e) => {
                setChosen(e.target.value);
              }}
              className="h-8 rounded-sm border border-control bg-surface px-2 text-sm text-fg"
            >
              {dimensions.map((name) => (
                <option key={name} value={name}>
                  {groupName(name)}
                </option>
              ))}
            </select>
          </div>
        )}
        <TextTable
          label={`Answers by ${group.toLowerCase()}`}
          columns={[
            { label: group, text: true },
            { label: "Counted" },
            { label: "No answer yet" },
            ...RATES.map(([, label]) => ({ label })),
          ]}
          rows={rows.map((row) => ({
            key: row.segment,
            cells: [
              row.segment,
              row.resolved.toLocaleString(),
              row.in_flight.toLocaleString(),
              ...RATES.map(([key]) => rateCell(row[key])),
            ],
          }))}
        />
        <Explain>
          <p>{data.headline.text}</p>
          <p>
            {`No answer yet: under ${String(rules.no_response_after_days)} days old with no reply, so in no rate. ${data.resolved.toLocaleString()} counted of ${data.applications.toLocaleString()} applications.`}
          </p>
          <p>
            {`Median days to an answer: ${median} (n = ${d.n.toLocaleString()}). Left out: ${d.still_waiting.toLocaleString()} still waiting, ${d.catch_up_excluded.toLocaleString()} same-day ${d.catch_up_excluded === 1 ? "entry" : "entries"} recorded late, ${d.timing_unknown.toLocaleString()} with no submission time.`}
          </p>
          {data.no_snapshot > 0 ? (
            <p>
              {`${data.no_snapshot.toLocaleString()} ${data.no_snapshot === 1 ? "has" : "have"} no record of what was sent, so ${data.no_snapshot === 1 ? "it sits" : "they sit"} in the group "unknown".`}
            </p>
          ) : null}
          <p>
            {`Under ${String(rules.rate_floor)} counted applications a cell shows "3 of 8", not a rate; — means none is counted yet. Each rate's range is its 95% interval. Two groups differ only when each has ${String(rules.compare_floor)} counted and the ranges do not overlap.`}
          </p>
        </Explain>
      </Panel>
      </div>
      {fast}
    </>
  );
}
