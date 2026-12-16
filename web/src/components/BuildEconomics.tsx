import { useEffect, useState } from "react";

import { getBuildEconomics } from "../api/client";
import type { BuildEconomics as BuildEconomicsData } from "../api/types";
import { formatCount, formatFraction, formatTimestamp } from "../lib/format";
import { formatDuration } from "../lib/runTrends";
import { Panel } from "./desk/DeskFrame";
import { type Col, DataTable, Explain, Lead, Part, measured } from "./PanelParts";

/*
 * T310: does building a résumé ahead of the fill session pay off? Each job counts once, at its first
 * delivery. A build that was never applied to is WASTED only once it has closed or the owner skipped
 * it: a lead still open is waiting, not wasted, and is left out of the settled rate. A lead delivered
 * only as an unrendered review-lane stub cost no build and is counted apart.
 *
 * No run stores a per-lead tailor time, so the cost is the run's whole tailor stage divided by what
 * it built: an average, and an upper bound. A run that was not timed, or built nothing, is a dash.
 */

type Board = BuildEconomicsData["boards"][number];
type Run = BuildEconomicsData["runs"][number];

const frac = (value: number | null) => measured(value, formatFraction);
const duration = (value: number | null) => measured(value, formatDuration);

const BOARD_COLS: Col<Board>[] = [
  { head: "Board", row: true, cell: (b) => b.board },
  { head: "Built", num: true, same: (b) => b.built, cell: (b) => formatCount(b.built) },
  { head: "Applied", num: true, same: (b) => b.applied, cell: (b) => formatCount(b.applied) },
  { head: "Closed, not applied", num: true, same: (b) => b.closed, cell: (b) => formatCount(b.closed) },
  { head: "Skipped", num: true, same: (b) => b.skipped, cell: (b) => formatCount(b.skipped) },
  { head: "Still open", num: true, same: (b) => b.open, cell: (b) => formatCount(b.open) },
  { head: "Applied ÷ built", num: true, same: (b) => b.apply_rate, cell: (b) => frac(b.apply_rate) },
  { head: "Applied ÷ settled", num: true, same: (b) => b.settled_rate, cell: (b) => frac(b.settled_rate) },
];

const RUN_COLS: Col<Run>[] = [
  { head: "Run", row: true, cell: (r) => r.id },
  { head: "Finished", cell: (r) => formatTimestamp(r.finished) },
  { head: "Built", num: true, same: (r) => r.built, cell: (r) => formatCount(r.built) },
  { head: "Not rendered", num: true, same: (r) => r.not_rendered, cell: (r) => formatCount(r.not_rendered) },
  { head: "Tailor stage", num: true, cell: (r) => duration(r.tailor_seconds) },
  { head: "Average per résumé", num: true, cell: (r) => duration(r.seconds_per_resume) },
];

export function BuildEconomics() {
  const [data, setData] = useState<BuildEconomicsData | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getBuildEconomics())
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
      <Panel title="Résumés built">
        <Lead>Résumés built could not be loaded.</Lead>
      </Panel>
    );
  }
  // `Array.isArray`: an older server answers a path it does not know with another shape.
  if (data === null || !Array.isArray(data.runs) || !Array.isArray(data.boards)) return null;

  const { totals } = data;
  const wasted = totals.closed + totals.skipped;

  return (
    <Panel title="Résumés built">
      <Part>
        <Lead>
          {formatCount(totals.built)} built, {formatCount(totals.applied)} applied to (
          {frac(totals.apply_rate)}), {formatCount(wasted)} wasted.
        </Lead>
        <Explain>
          <p>
            One résumé is counted per job, at its first delivery. Wasted means the job closed
            without being applied to ({formatCount(totals.closed)}) or was skipped (
            {formatCount(totals.skipped)}). {formatCount(totals.open)} are still open and are not
            counted as wasted. Of the builds whose outcome is settled,{" "}
            {frac(totals.settled_rate)} were applied to.
          </p>
          {data.not_rendered_leads === 0 ? null : (
            <p>
              {formatCount(data.not_rendered_leads)} jobs were delivered without a rendered PDF (an
              unrendered review stub or a failed compile), so no résumé was built for them and they
              are in none of these counts.
            </p>
          )}
          {data.applied_before_build_leads === 0 ? null : (
            <p>
              {formatCount(data.applied_before_build_leads)} jobs were applied to before their
              résumé was built, so the build was not what was sent and they are in none of these
              counts.
            </p>
          )}
          <p>
            Time per résumé is an average: the run&apos;s whole tailor stage divided by the résumés
            it built. No per-job time is stored, and the stage also delivers review stubs, so the
            real cost per résumé is lower. The by-run table covers the latest{" "}
            {formatCount(data.runs.length)} finished nightly runs; the totals are all time.
          </p>
        </Explain>
      </Part>
      <Part title="By board" end={<span className="text-sm text-fg-3">The source that first delivered the job</span>}>
        <DataTable label="Résumés built by board" rows={data.boards} cols={BOARD_COLS} rowKey={(b) => b.board} />
      </Part>
      <Part title="By run">
        <DataTable label="Résumés built by run" rows={data.runs} cols={RUN_COLS} rowKey={(r) => r.id} />
      </Part>
    </Panel>
  );
}
