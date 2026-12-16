import { useEffect, useState } from "react";

import { getPostingLifetime } from "../api/client";
import type { PostingLifetime as PostingLifetimeData } from "../api/types";
import { EM_DASH, formatCount, formatFraction } from "../lib/format";
import { Panel } from "./desk/DeskFrame";
import { Explain, Lead, TextTable } from "./PanelParts";

/*
 * T307: how long postings stay open, against how fast we apply. Lifetime is first seen to the
 * posting's first close, so postings that never closed are NOT in any median here: they are
 * counted apart (a posting that reopened is in the closed group, at its first close). That makes
 * the lifetime read short, which is the cautious direction for an urgency signal. "Reopened" is the share of closed postings that came back, i.e. how far a "closed"
 * lead can be trusted. A missing median is a dash, never zero days.
 */

function days(value: number | null): string {
  return value === null ? EM_DASH : `${value.toFixed(1)} d`;
}

function urgency(value: boolean | null): string {
  return value === null ? EM_DASH : value ? "Yes" : "No";
}

const TITLE = "How long jobs stay open";

export function PostingLifetime() {
  const [data, setData] = useState<PostingLifetimeData | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getPostingLifetime())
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
      <Panel title={TITLE}>
        <Lead>How long jobs stay open could not be loaded.</Lead>
      </Panel>
    );
  }
  if (data === null) return null;

  return (
    <div className="min-w-0 min-[1400px]:col-span-2">
      <Panel
        title={TITLE}
        end={
          <p className="text-sm text-fg-2 tabular-nums">
            {`Median ${days(data.closed.median_days)} · ${formatCount(data.closed.count)} closed`}
          </p>
        }
      >
        <Lead>
          {data.urgent === null
            ? "Urgency is not measured."
            : data.urgent
              ? "Jobs close faster than we apply."
              : "We apply before the typical job closes."}
        </Lead>
        {data.providers.length === 0 ? null : (
          <TextTable
            label="How long jobs stay open, by provider"
            columns={[
              { label: "Provider", text: true },
              { label: "Closed" },
              { label: "Never closed" },
              { label: "Median open" },
              { label: "90th percentile" },
              { label: "Median to apply" },
              { label: "Reopened" },
              { label: "Urgent" },
            ]}
            rows={data.providers.map((p) => ({
              key: p.provider,
              cells: [
                p.provider,
                formatCount(p.count),
                formatCount(p.never_closed),
                days(p.median_days),
                days(p.p90_days),
                days(p.to_apply.median_days),
                formatFraction(p.reopen_rate),
                urgency(p.urgent),
              ],
            }))}
          />
        )}
        {data.companies.length === 0 ? null : (
          <TextTable
            label="How long jobs stay open, by company"
            columns={[
              { label: "Company", text: true },
              { label: "Provider", text: true },
              { label: "Closed" },
              { label: "Never closed" },
              { label: "Median open" },
              { label: "90th percentile" },
            ]}
            rows={data.companies.map((c) => ({
              key: `${c.provider}/${c.company}`,
              cells: [
                c.company,
                c.provider,
                formatCount(c.count),
                formatCount(c.never_closed),
                days(c.median_days),
                days(c.p90_days),
              ],
            }))}
          />
        )}
        <Explain>
          <p>
            {`${formatCount(data.closed.count)} closed jobs: median open ${days(data.closed.median_days)}, 90th percentile ${days(data.closed.p90_days)}. Median time from first seen to applied ${days(data.to_apply.median_days)} (${formatCount(data.to_apply.count)} applied).`}
          </p>
          <p>
            {`${formatCount(data.never_closed)} jobs have never closed and are not in the medians. ${formatCount(data.reopen.postings)} closed jobs later reopened (${formatFraction(data.reopen.rate)} of closed), so a closed job is not final.`}
          </p>
          <p>
            {`Time open runs from first seen to the job's first close, so a job that reopened is counted at its first close. An import that gave no application date carries the import time instead, so ${formatCount(data.to_apply.excluded_imports)} imported jobs with no date are left out of time to apply. The company table lists companies with at least 5 closed jobs, most closed first.`}
          </p>
        </Explain>
      </Panel>
    </div>
  );
}
