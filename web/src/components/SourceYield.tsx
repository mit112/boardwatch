import { useEffect, useState } from "react";

import { getSourceYield } from "../api/client";
import type { FunnelSource, SourceYieldResponse } from "../api/types";
import { sourceYield } from "../lib/sourceYield";
import { Panel } from "./desk/DeskFrame";
import { type Col, DataTable, Explain, Lead, measured } from "./PanelParts";

const count = (n: number | null): string => measured(n, (v) => v.toLocaleString());

type Row = ReturnType<typeof sourceYield>[number];

const COLS: Col<Row>[] = [
  { head: "Source", row: true, cell: (r) => r.source },
  { head: "Open now", num: true, same: (r) => r.open, cell: (r) => count(r.open) },
  { head: "Eligible now", num: true, same: (r) => r.eligible, cell: (r) => count(r.eligible) },
  { head: "Résumés built", num: true, same: (r) => r.built, cell: (r) => count(r.built) },
  { head: "Applied", num: true, same: (r) => r.applied, cell: (r) => count(r.applied) },
  {
    head: "Applied ÷ built",
    num: true,
    same: (r) => r.applyRate,
    cell: (r) => measured(r.applyRate, (v) => `${(v * 100).toFixed(0)}%`),
  },
];

export function SourceYield({ boards }: { boards: FunnelSource[] }) {
  const [allTime, setAllTime] = useState<SourceYieldResponse["sources"] | null>(null);
  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getSourceYield())
      .then((r) => {
        if (live) setAllTime(r.sources);
      })
      .catch(() => {
        /* The snapshot columns still stand; the all-time ones read as not measured. */
      });
    return () => {
      live = false;
    };
  }, []);
  const rows = sourceYield(boards, allTime);

  return (
    <Panel title="Sources">
      <Lead>Open and eligible are this run; built and applied are all time.</Lead>
      <DataTable label="Yield per source" rows={rows} cols={COLS} rowKey={(r) => r.source} />
      <Explain>
        <p>
          Open and eligible are this run&apos;s snapshot. Built and applied are all time, each job
          counted once for the source that first delivered it.
        </p>
        <p>
          Only applied ÷ built is a rate; the two scopes are not divided into each other.
        </p>
      </Explain>
    </Panel>
  );
}
