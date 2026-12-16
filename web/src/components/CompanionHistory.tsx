import { useEffect, useState } from "react";

import { getCompanions } from "../api/client";
import type { Companion } from "../api/types";
import { Panel } from "./desk/DeskFrame";
import { type Col, DataTable, Lead, NOT_MEASURED, Part } from "./PanelParts";

/*
 * T295: each companion that keeps a nightly history (`docs/companions.md`) gets a table here:
 * its current state and summary, then one row per night and one column per count label. The
 * page prints what the companion reports and computes nothing, so a missing count says Not
 * measured, never a zero.
 */

type Night = NonNullable<Companion["history"]>[number];

function Table({ companion }: { companion: Companion }) {
  const history = companion.history ?? [];
  const labels = [...new Set(history.flatMap((h) => Object.keys(h.counts)))];
  const cols: Col<Night>[] = [
    { head: "Night", row: true, cell: (h) => h.label },
    ...labels.map(
      (c): Col<Night> => ({
        head: c,
        num: true,
        same: (h) => (c in h.counts ? h.counts[c] : null),
        cell: (h) => (c in h.counts ? String(h.counts[c]) : NOT_MEASURED),
      }),
    ),
  ];
  return (
    <Part title={companion.name}>
      <section aria-label={`${companion.name} history`} className="flex flex-col gap-4">
        <Lead>
          {companion.state}: {companion.summary}
        </Lead>
        <DataTable label={`${companion.name} by night`} rows={history} cols={cols} rowKey={(h) => h.label} />
      </section>
    </Part>
  );
}

export function CompanionHistory() {
  const [companions, setCompanions] = useState<Companion[]>([]);
  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getCompanions())
      .then((c) => {
        if (live) setCompanions(c.companions);
      })
      .catch(() => {
        /* The health strip already says when a companion cannot be read. */
      });
    return () => {
      live = false;
    };
  }, []);
  const withHistory = companions.filter((c) => (c.history ?? []).length > 0);
  if (withHistory.length === 0) return null;
  return (
    <Panel title="Companion nights">
      {withHistory.map((c) => (
        <Table key={c.name} companion={c} />
      ))}
    </Panel>
  );
}
