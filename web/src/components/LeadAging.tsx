import { useEffect, useState } from "react";

import { getLeadAging } from "../api/client";
import type { AgingSummary, LeadAging as LeadAgingData } from "../api/types";
import { Panel } from "./desk/DeskFrame";
import { Explain, CountList, Lead, TextTable } from "./PanelParts";

/*
 * T298: how long a delivered job waits before it is applied to, closed or skipped, and how many
 * closed before anyone applied, by the source that found them. Every delivered job counts once,
 * from its first delivery, including jobs held for review.
 */

const OUTCOME_LABEL = { applied: "Applied", closed: "Closed first", skipped: "Skipped" } as const;

function days(value: number | null): string {
  return value === null ? "—" : `${value.toFixed(1)} d`;
}

export function LeadAging() {
  const [data, setData] = useState<LeadAgingData | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getLeadAging())
      .then((d) => {
        if (live) setData(d);
      })
      .catch(() => {
        if (live) setFailed(true);
      });
    return () => {
      live = false;
    };
  }, []);

  if (failed) {
    return (
      <Panel title="How long jobs wait">
        <Lead>How long jobs wait could not be loaded.</Lead>
      </Panel>
    );
  }
  if (data === null) return null;
  const outcomes = Object.entries(data.outcomes) as [keyof typeof OUTCOME_LABEL, AgingSummary][];
  const boards = Object.entries(data.closed_before_applied_by_board).map(([label, count]) => ({
    label,
    count,
  }));
  // A table of zeros says nothing a sentence does not.
  const reached = outcomes.some(([, s]) => s.count > 0);

  return (
    <Panel
      title="How long jobs wait"
      end={<p className="text-sm text-fg-2 tabular-nums">{`${data.leads.toLocaleString()} jobs`}</p>}
    >
      {reached ? (
        <>
          <Lead>{`${data.still_waiting.toLocaleString()} have no outcome yet.`}</Lead>
          <TextTable
            label="How long jobs wait, by outcome"
            columns={[
              { label: "Outcome", text: true },
              { label: "Jobs" },
              { label: "Median wait" },
              { label: "90th percentile" },
            ]}
            rows={outcomes.map(([key, s]) => ({
              key,
              cells: [OUTCOME_LABEL[key], s.count.toLocaleString(), days(s.median_days), days(s.p90_days)],
            }))}
          />
        </>
      ) : (
        <Lead>{`No job has an outcome yet; ${data.still_waiting.toLocaleString()} are still waiting.`}</Lead>
      )}
      <CountList heading="Closed before anyone applied, by source" entries={boards} />
      <Explain>
        <p>Each delivered job is counted once, from its first delivery, including jobs held for review.</p>
        {(data.applied_date_unknown ?? 0) > 0 ? (
          <p>
            {`${data.applied_date_unknown!.toLocaleString()} were applied on a date nobody recorded (imported), so they are not in the waits.`}
          </p>
        ) : null}
      </Explain>
    </Panel>
  );
}
