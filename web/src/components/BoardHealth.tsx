import { useEffect, useState } from "react";

import { getBoardHealth } from "../api/client";
import type { BoardHealthProvider, BoardHealthResponse, BoardHealthRow } from "../api/types";
import { EM_DASH, formatCount, formatTimestamp } from "../lib/format";
import { Panel } from "./desk/DeskFrame";
import { type Col, DataTable, NOT_MEASURED, Part } from "./PanelParts";

/*
 * Board and provider health (T305): the boards that need an action, each with what to do, a
 * per-provider rollup, and the slowest boards. Everything is read from the store by
 * `GET /api/board-health`; this component decides nothing about a board's health, it prints
 * what the server decided. The one thing it does own is the unknown case: an `issue` this
 * bundle has never heard of renders as "unknown status", never as a dropped row.
 *
 * Advice, not a page failure: a failed or missing endpoint renders nothing, so the run page
 * above it is unaffected (same stance as `PipelineHealthStrip`).
 */

const KNOWN_ISSUES = new Set([
  "dead",
  "unreachable",
  "error",
  "mismatch",
  "partial",
  "empty",
  "unknown",
]);
const UNKNOWN_LABEL = "unknown status";
const UNKNOWN_ACTION = "the status is not recognised; check the board by hand";

const COUNT_COLUMNS: [keyof BoardHealthProvider, string][] = [
  ["dead", "dead"],
  ["unreachable", "unreachable"],
  ["error", "failing"],
  ["mismatch", "count mismatch"],
  ["partial", "partial"],
  ["empty", "empty"],
  ["unknown", "unknown"],
];

function seconds(value: number | null): string {
  return value == null ? NOT_MEASURED : `${value.toFixed(1)} s`;
}

function label(row: BoardHealthRow): string {
  return KNOWN_ISSUES.has(row.issue) && row.label !== "" ? row.label : UNKNOWN_LABEL;
}

function action(row: BoardHealthRow): string {
  return KNOWN_ISSUES.has(row.issue) && row.action !== "" ? row.action : UNKNOWN_ACTION;
}

function detail(row: BoardHealthRow): string {
  const parts: string[] = [];
  if (row.last_health != null) parts.push(`probe ${row.last_health}`);
  if (row.scan_status != null) parts.push(`scan ${row.scan_status}`);
  if (row.missing != null && row.reported_total != null && row.enumerated != null) {
    parts.push(
      `board says ${formatCount(row.reported_total)}, scan counted ${formatCount(row.enumerated)}`,
    );
  }
  return parts.join(" · ");
}

type Slow = BoardHealthResponse["slowest"][number];

const num = (n: number) => formatCount(n);

export function BoardHealth() {
  const [data, setData] = useState<BoardHealthResponse | null>(null);

  useEffect(() => {
    let live = true;
    // `Promise.resolve().then` so a client mock with no such export is one rejected promise
    // here, not a throw during render of every page that mocks the client.
    void Promise.resolve()
      .then(() => getBoardHealth())
      .then((response) => {
        if (live) setData(response);
      })
      .catch(() => {
        /* Advice, not a page failure. */
      });
    return () => {
      live = false;
    };
  }, []);

  if (data === null) return null;

  const providerCols: Col<BoardHealthProvider>[] = [
    { head: "Provider", row: true, cell: (p) => p.provider },
    { head: "Boards", num: true, same: (p) => p.boards, cell: (p) => num(p.boards) },
    ...COUNT_COLUMNS.map(
      ([key, heading]): Col<BoardHealthProvider> => ({
        head: heading.charAt(0).toUpperCase() + heading.slice(1),
        num: true,
        same: (p) => p[key],
        cell: (p) => num(p[key] as number),
      }),
    ),
    {
      head: "Listing gate skipped",
      num: true,
      same: (p) => p.gated_postings,
      cell: (p) =>
        p.gated_postings === 0 ? EM_DASH : `${num(p.gated_postings)} on ${num(p.gated_boards)}`,
    },
    { head: "Scan avg", num: true, same: (p) => p.seconds_avg, cell: (p) => seconds(p.seconds_avg) },
    { head: "Scan max", num: true, same: (p) => p.seconds_max, cell: (p) => seconds(p.seconds_max) },
  ];
  const attentionCols: Col<BoardHealthRow>[] = [
    {
      head: "Board",
      row: true,
      cell: (r) => (
        <>
          {r.name}
          <span className="block font-display text-xs text-fg-3">{r.slug}</span>
        </>
      ),
    },
    { head: "Provider", same: (r) => r.provider, cell: (r) => r.provider },
    { head: "Status", cell: (r) => label(r) },
    { head: "What to do", wrap: true, cell: (r) => action(r) },
    {
      head: "Evidence",
      wrap: true,
      cell: (r) => (
        <>
          {detail(r)}
          {r.error == null || r.error === "" ? null : (
            <span className="block break-words text-fg-3">{r.error}</span>
          )}
        </>
      ),
    },
    { head: "Scanned", cell: (r) => formatTimestamp(r.scanned_at) },
  ];
  const slowCols: Col<Slow>[] = [
    { head: "Board", row: true, cell: (s) => s.name },
    { head: "Provider", same: (s) => s.provider, cell: (s) => s.provider },
    { head: "Scan time", num: true, cell: (s) => seconds(s.seconds) },
    { head: "Status", same: (s) => s.scan_status, cell: (s) => s.scan_status },
    { head: "Scanned", cell: (s) => formatTimestamp(s.scanned_at) },
  ];

  return (
    <Panel
      title="Board health"
      end={
        <span className="text-sm text-fg-3">
          {formatCount(data.watched_boards)} watched · {formatCount(data.boards.length)} need attention
        </span>
      }
    >
      <Part title="By provider">
        <DataTable
          label="Board health by provider"
          rows={data.providers}
          cols={providerCols}
          rowKey={(p) => p.provider}
        />
        <p className="text-xs text-fg-3">
          The listing gate skips listings on purpose (a setting, not a failure), so it never makes a
          board need attention. Scan time is the latest scan that read the board.
        </p>
      </Part>

      <Part title="Needs attention">
        {data.boards.length === 0 ? (
          <p role="status" className="text-sm text-fg-2">
            No watched board needs attention.
          </p>
        ) : (
          <DataTable
            label="Boards that need attention"
            rows={data.boards}
            cols={attentionCols}
            rowKey={(r) => `${String(r.company_id)}:${r.issue}`}
          />
        )}
      </Part>

      {data.slowest.length === 0 ? null : (
        <Part title="Slowest boards">
          <DataTable label="Slowest boards" rows={data.slowest} cols={slowCols} rowKey={(s) => s.company_id} />
        </Part>
      )}
    </Panel>
  );
}
