import { useEffect, useState } from "react";

import { getFastRejections } from "../api/client";
import type { FastRejectionRow, FastRejections as FastRejectionsData } from "../api/types";
import { Panel } from "./desk/DeskFrame";
import { Explain, Lead, useAtRest } from "./PanelParts";

/*
 * T400: its own panel beside Answers, the rejections that came within two days of submitting, with
 * the rules of each posting's eligibility chain that could not decide. A possible unstated
 * requirement, never a verdict: the server never lists an `unmet` rule, and nothing here changes
 * a verdict or a rank.
 */

const hours = new Intl.NumberFormat(undefined, {
  minimumFractionDigits: 1,
  maximumFractionDigits: 1,
});

function evaluationNote(row: FastRejectionRow): string {
  return row.evaluation === "historical"
    ? "Stored evaluation, not the current one"
    : "Current evaluation";
}

function Rows({ rows }: { rows: FastRejectionRow[] }) {
  const { shown, more } = useAtRest(rows);
  return (
    <div className="flex flex-col gap-2">
      <ul aria-label="Fast rejections by application" className="text-sm">
        {shown.map((row) => (
          <li key={row.application_id} className="flex flex-col gap-1 border-b border-divider py-2">
            <p className="flex items-baseline justify-between gap-6 text-fg">
              <span className="min-w-0 truncate">
                {row.posting_id === null
                  ? "Job not recorded"
                  : `${row.company ?? "—"} — ${row.title ?? "—"}`}
              </span>
              <span className="text-fg-2 tabular-nums">{`${hours.format(row.hours_to_rejection)} h`}</span>
            </p>
            {/* "No evaluation of the version sent" is true of most rows: the closed disclosure counts it. */}
            {row.evaluation === null ? null : <p className="text-fg-3">{evaluationNote(row)}</p>}
            {row.evaluation !== null && row.abstains.length === 0 ? (
              <p className="text-fg-2">No rule abstained on this job.</p>
            ) : null}
            {row.abstains.length === 0 ? null : (
              <ul className="flex flex-col gap-0.5 text-fg-2">
                {row.abstains.map((a, i) => (
                  // A rule can abstain twice on one job (two matches in the job text).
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
      {more}
    </div>
  );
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
      <Panel title="Rejected within two days">
        <Lead>Fast rejections could not be loaded.</Lead>
      </Panel>
    );
  }
  if (data === null) return null;

  const title =
    data.window_hours === 48 ? "Rejected within two days" : `Rejected within ${String(data.window_hours)} hours`;
  if (data.listed === 0) {
    return (
      <Panel title={title}>
        <Lead>{`No application was rejected within ${String(data.window_hours)} h of submitting.`}</Lead>
      </Panel>
    );
  }

  return (
    <Panel
      title={title}
      end={
        <p className="text-sm text-fg-2 tabular-nums">
          {`${data.listed.toLocaleString()} ${data.listed === 1 ? "application" : "applications"}`}
        </p>
      }
    >
      <Lead>An answer that fast usually comes from an automated screen.</Lead>
      <Rows rows={data.rows} />
      <Explain>
        <p>
          {`${data.listed.toLocaleString()} ${data.listed === 1 ? "application was" : "applications were"} rejected within ${String(data.window_hours)} h of submitting. Each is shown with the rules that could not decide on its job: a ${data.wording}, never a verdict. If one names a fact you can state, add it to your profile.`}
        </p>
        {data.historical_evaluation > 0 ? (
          <p>
            {`${data.historical_evaluation.toLocaleString()} of the ${data.with_evaluation.toLocaleString()} evaluations ${data.historical_evaluation === 1 ? "is" : "are"} historical: made with an earlier profile or rules catalog.`}
          </p>
        ) : null}
        {data.families.length === 0 ? null : (
          <ul aria-label="Abstaining rule families" className="text-fg">
            {data.families.map((f) => (
              <li key={f.family}>
                <span className="font-mono text-xs">{f.family}</span>
                {` abstained on ${f.rejections.toLocaleString()} of ${data.with_evaluation.toLocaleString()}`}
              </li>
            ))}
          </ul>
        )}
        {data.without_evaluation > 0 ? (
          <p>
            {`${data.without_evaluation.toLocaleString()} ${data.without_evaluation === 1 ? "has" : "have"} no evaluation of the version sent and ${data.without_evaluation === 1 ? "is" : "are"} not in the counts.`}
          </p>
        ) : null}
      </Explain>
    </Panel>
  );
}
