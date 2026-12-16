import { useEffect, useState } from "react";

import { getCompanyHiring } from "../api/client";
import type { CompanyHiring as CompanyHiringData } from "../api/types";
import { formatAge, formatCount } from "../lib/format";
import { Panel } from "./desk/DeskFrame";
import { type Col, DataTable, Explain, Lead, NOT_MEASURED } from "./PanelParts";

/*
 * T308: who posts steadily, and how much of it is eligible. Rows are sorted by eligible per week.
 * "New" is postings first seen inside the trailing window. "Eligible" is the posting's CURRENT
 * deterministic verdict, so it counts a posting that arrived in the window and reads eligible now;
 * an abstain is neither eligible nor ineligible and is not shown as either. Applied and withdrawn
 * are jobs, all time. With no profile there is no verdict, and the eligible columns read as dashes,
 * never zero. The first load after a run is slow (the server reads the whole evaluation table
 * once, then keeps the answer), so the loading line says so.
 */

function perWeek(value: number | null): string {
  return value == null
    ? NOT_MEASURED
    : value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

type Row = CompanyHiringData["rows"][number];

const COLS: Col<Row>[] = [
  {
    head: "Company",
    row: true,
    cell: (r) => (
      <>
        {r.company}
        <span className="pl-2 text-xs text-fg-3">{r.provider}</span>
      </>
    ),
  },
  { head: "New / wk", num: true, same: (r) => r.new_per_week, cell: (r) => perWeek(r.new_per_week) },
  { head: "Eligible / wk", num: true, same: (r) => r.eligible_per_week, cell: (r) => perWeek(r.eligible_per_week) },
  { head: "New", num: true, same: (r) => r.new, cell: (r) => formatCount(r.new) },
  { head: "Eligible", num: true, same: (r) => r.eligible, cell: (r) => (r.eligible == null ? NOT_MEASURED : formatCount(r.eligible)) },
  { head: "Applied", num: true, same: (r) => r.applied, cell: (r) => formatCount(r.applied) },
  { head: "Withdrawn", num: true, same: (r) => r.withdrawn, cell: (r) => formatCount(r.withdrawn) },
  {
    head: "Newest open eligible role",
    cell: (r) =>
      r.newest_open_eligible === null ? (
        NOT_MEASURED
      ) : (
        <>
          {r.newest_open_eligible.title}
          <span className="pl-2 text-xs text-fg-3">
            {formatAge(Math.floor(r.newest_open_eligible.age_days))}
          </span>
        </>
      ),
  },
];

export function CompanyHiring() {
  const [data, setData] = useState<CompanyHiringData | null>(null);
  const [failed, setFailed] = useState(false);
  const [watchedOnly, setWatchedOnly] = useState(false);

  useEffect(() => {
    let live = true;
    void Promise.resolve()
      .then(() => getCompanyHiring())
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
      <Panel title="Company hiring">
        <Lead>Company hiring could not be loaded.</Lead>
      </Panel>
    );
  }
  if (data === null) {
    return (
      <Panel title="Company hiring">
        <Lead>Loading company hiring. The first load after a run can take a minute.</Lead>
      </Panel>
    );
  }

  const weeks = data.window_days / 7;
  const rows = watchedOnly ? data.watched_rows : data.rows;

  return (
    <Panel
      title="Company hiring"
      end={
        <label className="flex min-h-8 items-center gap-2 text-sm text-fg-2">
          <input
            type="checkbox"
            checked={watchedOnly}
            onChange={(event) => {
              setWatchedOnly(event.target.checked);
            }}
          />
          Watched companies only
        </label>
      }
    >
      <Lead>
        {formatCount(data.new)} new jobs across {formatCount(data.companies)} companies in the last{" "}
        {formatCount(data.window_days)} days
        {data.eligible === null ? "" : `, ${formatCount(data.eligible)} eligible now`}.
      </Lead>
      {data.eligible_known ? null : (
        <p className="text-sm text-fg">
          There is no profile, so no job has a verdict: eligible is not measured.
        </p>
      )}
      {rows.length === 0 ? (
        <Lead>
          {watchedOnly
            ? "No watched company has a new job in this window."
            : "No company has a new job in this window."}
        </Lead>
      ) : (
        <DataTable
          label={`Top ${formatCount(rows.length)} ${watchedOnly ? "watched " : ""}companies`}
          rows={rows}
          cols={COLS}
          rowKey={(r) => r.company_id}
        />
      )}
      <Explain>
        <p>
          New is jobs first seen in the last {formatCount(weeks)} weeks. Rows are sorted by eligible
          per week, then new per week.
        </p>
        <p>
          Eligible is the job&apos;s current rule verdict, so it counts a job that arrived in the
          window and is eligible today. Jobs the rules could not decide are neither eligible nor
          ineligible and are not counted as either.
        </p>
        <p>
          Applied and withdrawn are jobs, all time; a job whose only application was withdrawn
          counts under withdrawn, not applied.
        </p>
      </Explain>
    </Panel>
  );
}
