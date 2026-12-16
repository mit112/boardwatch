import { useEffect, useState } from "react";

import { getStoreHygiene } from "../api/client";
import type { StoreHygiene as StoreHygieneData } from "../api/types";
import { formatCount, formatTimestamp } from "../lib/format";
import { Panel } from "./desk/DeskFrame";
import { type Col, DataTable, Explain, Lead, NOT_MEASURED, Part } from "./PanelParts";

/*
 * T313: is the quarantine draining, how often does grouping merge duplicates, how big is the store.
 * A bucket that holds bodies and never drains is a leak, so a stalled drain is said in words, not
 * left to a number. Table sizes are counts where one finishes in time and the highest row id
 * (marked ≈) where not. Store growth per run comes from the size each nightly funnel recorded;
 * a run before that, or an unreadable file, shows a dash, never 0, and with no recorded run at
 * all the panel says so instead of drawing a table.
 */

function gigabytes(bytes: number): string {
  return `${(bytes / 1e9).toFixed(1)} GB`;
}

function megabytes(bytes: number | null): string {
  return bytes === null ? NOT_MEASURED : `${(bytes / 1e6).toFixed(1)} MB`;
}

function growth(bytes: number | null): string {
  if (bytes === null) return NOT_MEASURED;
  const sign = bytes < 0 ? "\u2212" : "+";
  return `${sign}${(Math.abs(bytes) / 1e6).toFixed(1)} MB`;
}

function days(value: number | null): string {
  return value === null ? "none" : `${value.toFixed(1)} d`;
}

type Week = StoreHygieneData["quarantine"]["weekly"][number];
type Merge = StoreHygieneData["grouping"]["weekly"][number];
type Size = StoreHygieneData["store"]["series"][number];
type Table = StoreHygieneData["tables"]["rows"][number];

const WEEK_COLS: Col<Week>[] = [
  { head: "Week of", row: true, cell: (w) => w.week_start },
  { head: "Held back", num: true, same: (w) => w.quarantined, cell: (w) => formatCount(w.quarantined) },
  { head: "Drained", num: true, same: (w) => w.drained, cell: (w) => formatCount(w.drained) },
];
const MERGE_COLS: Col<Merge>[] = [
  { head: "Week of", row: true, cell: (w) => w.week_start },
  { head: "Merged", num: true, same: (w) => w.merges, cell: (w) => formatCount(w.merges) },
];
const SIZE_COLS: Col<Size>[] = [
  { head: "Run", row: true, cell: (r) => r.run_id },
  { head: "Finished", cell: (r) => formatTimestamp(r.finished) },
  { head: "Database", num: true, same: (r) => r.db_bytes, cell: (r) => (r.db_bytes === null ? NOT_MEASURED : gigabytes(r.db_bytes)) },
  { head: "Log", num: true, same: (r) => r.wal_bytes, cell: (r) => megabytes(r.wal_bytes) },
  { head: "Database growth", num: true, same: (r) => r.growth_bytes, cell: (r) => growth(r.growth_bytes) },
];
const TABLE_COLS: Col<Table>[] = [
  { head: "Table", row: true, cell: (t) => t.name },
  { head: "Rows", num: true, cell: (t) => `${t.exact ? "" : "≈ "}${formatCount(t.rows)}` },
];

export function StoreHygiene() {
  const [data, setData] = useState<StoreHygieneData | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getStoreHygiene())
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
      <Panel title="Store health">
        <Lead>Store health could not be loaded.</Lead>
      </Panel>
    );
  }
  if (data === null) return null;
  const { quarantine: q, grouping: g, store, tables } = data;

  return (
    <Panel title="Store health">
      <Part title="Held back">
        <Lead>
          {formatCount(q.held)} held, {formatCount(q.drained)} drained. Oldest held:{" "}
          {days(q.oldest_held_days)}. Last drain:{" "}
          {q.days_since_drain === null ? "never" : `${q.days_since_drain.toFixed(1)} d ago`}.
        </Lead>
        {q.stalled ? (
          <p role="alert" className="text-sm text-fg">
            The drain has stalled: {formatCount(q.held)} are held and none has drained in the last{" "}
            {q.stall_days} days.
          </p>
        ) : null}
        <DataTable label="Held back by week" rows={q.weekly} cols={WEEK_COLS} rowKey={(w) => w.week_start} />
      </Part>

      <Part title="Duplicate grouping">
        <Lead>
          {formatCount(g.merges)} merges
          {g.per_1000_postings === null
            ? "."
            : `, ${g.per_1000_postings.toFixed(2)} per 1,000 of about ${formatCount(g.postings_approx)} jobs stored.`}{" "}
          {g.methods
            .map(
              (m) =>
                `${formatCount(m.count)} by ${m.method}${m.algorithm_version === null ? "" : ` ${m.algorithm_version}`}`,
            )
            .join(", ")}
        </Lead>
        <DataTable label="Merges by week" rows={g.weekly} cols={MERGE_COLS} rowKey={(w) => w.week_start} />
      </Part>

      <Part title="Size">
        <Lead>
          {gigabytes(store.total_bytes)} on disk ({gigabytes(store.db_bytes)} database,{" "}
          {gigabytes(store.wal_bytes)} write-ahead log).
        </Lead>
        {store.growth_recorded ? (
          <DataTable label="Store size by run" rows={store.series} cols={SIZE_COLS} rowKey={(r) => r.run_id} />
        ) : (
          <p className="text-sm text-fg-3">{NOT_MEASURED}: no run shown has a recorded size yet, so no growth is shown.</p>
        )}
        <DataTable label="Largest tables by rows" rows={tables.rows} cols={TABLE_COLS} rowKey={(t) => t.name} />
      </Part>

      <Explain>
        <p>A job can move more than once, so merges can outnumber jobs.</p>
        <p>
          Table sizes are counts where one finishes in time, and the highest row id (marked ≈) where
          not. Store growth per run comes from the size each nightly run recorded; a run before that
          shows Not measured, never 0.
        </p>
      </Explain>
    </Panel>
  );
}
