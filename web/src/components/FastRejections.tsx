import { useEffect, useState } from "react";

import { getFastRejections } from "../api/client";
import type { FastRejectionRow, FastRejections as FastRejectionsData } from "../api/types";

/*
 * T400: inside the Outcomes panel, the rejections that came within two days of submitting, with
 * the rules of each posting's eligibility chain that could not decide. A possible unstated
 * requirement, never a verdict: the server never lists an `unmet` rule, and nothing here changes
 * a verdict or a rank.
 */

const hours = new Intl.NumberFormat(undefined, {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});

function evaluationNote(row: FastRejectionRow): string {
  if (row.evaluation === null) return "no evaluation of the version sent";
  return row.evaluation === "historical"
    ? "stored evaluation, not the current one"
    : "current evaluation";
}

/** `refresh` changes when the applied list reloads; a status change can add a rejection. */
export function FastRejections({ refresh }: { refresh?: unknown }) {
  const [data, setData] = useState<FastRejectionsData | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getFastRejections())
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
      <section aria-label="Fast rejections" className="mt-4 text-sm text-fg-2">
        Fast rejections could not be loaded.
      </section>
    );
  }
  if (data === null) return null;

  const heading = (
    <h4 className="text-sm font-semibold text-fg">
      Fast rejections: possible unstated requirements
    </h4>
  );
  if (data.listed === 0) {
    return (
      <section aria-label="Fast rejections" className="mt-4">
        {heading}
        <p className="mt-1 max-w-[70ch] text-sm text-fg-2">
          {`No application was rejected within ${String(data.window_hours)} h of submitting.`}
        </p>
      </section>
    );
  }

  return (
    <section aria-label="Fast rejections" className="mt-4">
      {heading}
      <p className="mt-1 max-w-[70ch] text-sm text-fg-2">
        {`${data.listed.toLocaleString()} ${data.listed === 1 ? "application was" : "applications were"} rejected within ${String(data.window_hours)} h of submitting. An answer that fast usually comes from an automated screen. Below are the rules that could not decide on each posting: a ${data.wording}, never a verdict. If one names a fact you can state, add it to your profile.`}
      </p>
      {data.historical_evaluation > 0 ? (
        <p className="mt-1 max-w-[70ch] text-sm text-fg-2">
          {`${data.historical_evaluation.toLocaleString()} of the ${data.with_evaluation.toLocaleString()} evaluations below ${data.historical_evaluation === 1 ? "is" : "are"} historical: made with an earlier profile or rules catalog.`}
        </p>
      ) : null}
      {data.families.length === 0 ? null : (
        <ul aria-label="Abstaining rule families" className="mt-2 text-sm text-fg">
          {data.families.map((f) => (
            <li key={f.family}>
              <span className="font-mono text-xs">{f.family}</span>
              {` abstained on ${f.rejections.toLocaleString()} of ${data.with_evaluation.toLocaleString()}`}
            </li>
          ))}
        </ul>
      )}
      {data.without_evaluation > 0 ? (
        <p className="mt-1 max-w-[70ch] text-sm text-fg-2">
          {`${data.without_evaluation.toLocaleString()} ${data.without_evaluation === 1 ? "has" : "have"} no evaluation of the version sent and ${data.without_evaluation === 1 ? "is" : "are"} not in the counts.`}
        </p>
      ) : null}
      <ul aria-label="Fast rejections by application" className="mt-3 flex flex-col gap-2 text-sm">
        {data.rows.map((row) => (
          <li key={row.application_id} className="rounded-sm bg-surface-2 px-3 py-2">
            <p className="text-fg">
              {row.posting_id === null
                ? "Posting not recorded"
                : `${row.company ?? "—"} — ${row.title ?? "—"}`}
              <span className="text-fg-2">
                {` · rejected after ${hours.format(row.hours_to_rejection)} h · ${evaluationNote(row)}`}
              </span>
            </p>
            {row.evaluation !== null && row.abstains.length === 0 ? (
              <p className="mt-1 text-fg-2">No rule abstained on this posting.</p>
            ) : null}
            {row.abstains.length === 0 ? null : (
              <ul className="mt-1 flex flex-col gap-0.5 text-fg-2">
                {row.abstains.map((a, i) => (
                  // A rule can abstain twice on one posting (two matches in the JD).
                  <li key={`${a.rule_id}-${String(i)}`}>
                    <span className="font-mono text-xs text-fg">{a.rule_id}</span>
                    {` (${a.requiredness}): ${
                      a.missing_fact !== null
                        ? `missing fact ${a.missing_fact}`
                        : a.reason !== null
                          ? `reason ${a.reason}`
                          : "no reason recorded"
                    }`}
                  </li>
                ))}
              </ul>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
