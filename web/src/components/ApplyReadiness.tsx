import { useEffect, useMemo, useState } from "react";

import { getCompanions } from "../api/client";
import type { AppliedRow, Companion } from "../api/types";
import { applicationPace } from "../lib/applicationPace";
import { applyReadiness, LOW_DAYS } from "../lib/applyReadiness";
import { Panel } from "./desk/DeskFrame";
import { Explain, CountList, Lead } from "./PanelParts";

/*
 * T296: fillable jobs by board, dropped and waiting by reason, and days of capacity at the
 * trailing 7-day pace. The plan is a companion's report; the pace is this page's own rows, so the
 * pace line shows even with no companion installed.
 */

export function ApplyReadiness({ rows }: { rows: AppliedRow[] }) {
  const [companions, setCompanions] = useState<Companion[]>([]);
  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getCompanions())
      .then((c) => {
        if (live) setCompanions(c.companions);
      })
      .catch(() => {
        /* No plan shown rather than a wrong one; the pace line still stands. */
      });
    return () => {
      live = false;
    };
  }, []);

  const perDay = useMemo(
    () => applicationPace(rows, new Date()).average,
    [rows],
  );
  const r = applyReadiness(companions, perDay);
  const pace = `${perDay.toFixed(1)} applications a day over the last 7 days`;

  return (
    <Panel
      title="Ready to apply"
      end={
        r.source === null ? null : (
          <p className="text-sm text-fg-2 tabular-nums">
            {`${r.fillableTotal.toLocaleString()} fillable jobs`}
          </p>
        )
      }
    >
      {r.source === null ? (
        <Lead>No apply plan reported. Pace: {pace}.</Lead>
      ) : (
        <>
          <Lead>
            {r.days === null ? (
              "No applications in the last 7 days, so no capacity estimate."
            ) : (
              <>
                About <span className="tabular-nums">{r.days.toFixed(1)}</span> days at {pace}.
              </>
            )}
          </Lead>
          {r.low ? (
            <p data-tone="amber" className="text-sm text-warn">
              Under {String(LOW_DAYS)} days of ready jobs.
            </p>
          ) : null}
          <div className="flex flex-wrap gap-x-8 gap-y-6">
            <CountList heading="Fillable by board" entries={r.fillable} />
            <CountList heading="Dropped by reason" entries={r.dropped} />
            <CountList heading="Waiting by reason" entries={r.waiting} />
          </div>
          <Explain>
            <p>
              From {r.source}
              {r.updatedAt === null ? "" : `, updated ${new Date(r.updatedAt).toLocaleString()}`}.
            </p>
          </Explain>
        </>
      )}
    </Panel>
  );
}
