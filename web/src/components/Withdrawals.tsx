import { useEffect, useState } from "react";

import { getWithdrawals } from "../api/client";
import type { Withdrawal } from "../api/types";
import { Panel } from "./desk/DeskFrame";
import { Explain, Lead, useAtRest } from "./PanelParts";

/*
 * T311: every withdrawal with its reason. Withdrawals show where gating let something through,
 * so the reason is the point. Two kinds, never merged: an application pulled back after it was
 * sent, and a job declined before it was sent. Outcomes past "applied" are out of scope.
 */

function when(iso: string): string {
  return new Date(iso).toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}

/** `refresh` is any value that changes when the applied list reloads (a status change can add a
 * withdrawal); the panel re-reads on each change. */
export function Withdrawals({ refresh }: { refresh?: unknown }) {
  const [rows, setRows] = useState<Withdrawal[] | null>(null);
  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getWithdrawals())
      .then((r) => {
        if (live) setRows(r.withdrawals);
      })
      .catch(() => {
        /* The applied list above still shows each withdrawn row's status. */
      });
    return () => {
      live = false;
    };
  }, [refresh]);
  const { shown, more } = useAtRest(rows ?? []);
  if (rows === null) return null;
  if (rows.length === 0) {
    return (
      <Panel title="Withdrawn">
        <Lead>Nothing has been withdrawn.</Lead>
      </Panel>
    );
  }
  const after = rows.filter((r) => r.kind === "after_applying").length;
  const companies = new Set(rows.map((r) => r.company ?? "")).size;

  return (
    <Panel
      title="Withdrawn"
      end={<p className="text-sm text-fg-2 tabular-nums">{`${rows.length.toLocaleString()} withdrawn`}</p>}
    >
      <Lead>{`${after} pulled back after applying, ${rows.length - after} declined before sending.`}</Lead>
      <div className="flex flex-col gap-2">
        <ul className="text-sm">
          {shown.map((r) => (
            <li key={r.application_id} className="flex flex-col gap-1 border-b border-divider py-2">
              <p className="flex items-baseline justify-between gap-6 text-fg">
                <span className="min-w-0 truncate">
                  {r.company ?? "Unknown company"} — {r.title ?? "untitled"}
                </span>
                <span className="text-xs whitespace-nowrap text-fg-3 tabular-nums">
                  {r.kind === "after_applying"
                    ? `${r.days_after_applying === null ? "" : `${r.days_after_applying.toFixed(1)} days `}after applying · ${when(r.withdrawn_at)}`
                    : `Declined before sending · ${when(r.withdrawn_at)}`}
                </span>
              </p>
              <p className="text-fg-2">{r.note ?? "No reason recorded."}</p>
            </li>
          ))}
        </ul>
        {more}
      </div>
      <Explain>
        <p>
          {`${rows.length} withdrawn across ${companies} ${companies === 1 ? "company" : "companies"}. Two kinds, never merged: an application pulled back after it was sent, and a job declined before it was sent.`}
        </p>
      </Explain>
    </Panel>
  );
}
