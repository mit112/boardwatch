import type { ReactNode } from "react";
import { useState } from "react";

import type { FunnelStage, RunFunnel, RunSummary } from "../api/types";
import { formatFraction } from "../lib/format";
import { resumesMade } from "../lib/runVerdict";
import { Pager } from "./desk/Pager";
import { Panel } from "./desk/DeskFrame";
import { type Col, DataTable, Explain, plain } from "./PanelParts";

/*
 * The panels of the Runs screen. A value the record does not hold reads "Not recorded", never 0:
 * `null` means nobody measured it.
 */

const NOT_RECORDED = "Not recorded";
const count = (value: number | null | undefined): string =>
  value == null ? NOT_RECORDED : value.toLocaleString();

const formatSeconds = (seconds: number): string => `${seconds.toFixed(1)} s`;

const HEAD = "px-3 py-2 text-xs font-normal text-fg-3";
const left = `${HEAD} text-left`;
const right = `${HEAD} whitespace-nowrap text-right`;

/* Stage and drop notes are written for engineers: `code` spans become <code>, and everything else
 * stays text, never markup. Deliberately not a markdown library. */
function withCode(text: string, keyPrefix: string): ReactNode[] {
  return text.split(/(`[^`]+`)/).map((part, index) =>
    part.length > 1 && part.startsWith("`") && part.endsWith("`") ? (
      <code key={`${keyPrefix}:${String(index)}`} className="font-display text-fg-2">
        {part.slice(1, -1)}
      </code>
    ) : (
      part
    ),
  );
}

/** The first sentence, and the rest. The first is the answer; the rest is the argument. */
function splitFirstSentence(note: string): [string, string] {
  const match = /^(.*?[.!?])\s+(\S.*)$/s.exec(note);
  if (match === null) return [note, ""];
  return [match[1] ?? note, match[2] ?? ""];
}

function StageNote({ name, note }: { name: string; note: string }) {
  const [lead, rest] = splitFirstSentence(note);
  return (
    <div>
      <p className="text-xs text-fg-3">{withCode(lead, `${name}:note`)}</p>
      {rest === "" ? null : (
        <details>
          <summary className="flex min-h-8 cursor-pointer items-center text-xs text-fg-3 hover:text-fg-2">
            Why
          </summary>
          <p className="pb-1 text-xs text-fg-3">{withCode(rest, `${name}:why`)}</p>
        </details>
      )}
    </div>
  );
}

function Stage({ stage, seconds }: { stage: FunnelStage; seconds: number | undefined }) {
  return (
    <li className="flex flex-col gap-2 py-4 first:pt-0 last:pb-0">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <h3 title={stage.name} className="text-sm font-semibold text-fg">
          {plain(stage.name)}
        </h3>
        {seconds === undefined ? null : (
          <span className="text-sm text-fg-3 tabular-nums">{formatSeconds(seconds)}</span>
        )}
      </div>
      {stage.instrumented ? (
        <p className="text-sm text-fg-2 tabular-nums">
          {count(stage.entered)} entered {"→"} {count(stage.advanced)} advanced
        </p>
      ) : (
        <p className="text-sm text-fg-2">
          Not measured. This step reported nothing, which is not the same as zero.
        </p>
      )}
      {stage.derived || stage.reconciled === false ? (
        <p className="flex flex-wrap gap-2">
          {stage.derived ? (
            <span
              className="rounded-sm border border-control px-2 py-0.5 text-xs text-fg-2"
              title="One drop bucket is the remainder of the others, so this step adds up by construction. Bookkeeping, not evidence."
            >
              Adds up by design
            </span>
          ) : null}
          {stage.reconciled === false ? (
            <span className="rounded-sm border border-fg-2 px-2 py-0.5 text-xs text-fg">
              Counts do not add up
            </span>
          ) : null}
        </p>
      ) : null}
      {stage.note === "" ? null : <StageNote name={stage.name} note={stage.note} />}
      {!stage.instrumented ? null : stage.drops.length === 0 ? (
        <p className="text-xs text-fg-3">No drops recorded</p>
      ) : (
        <ul className="divide-y divide-divider">
          {stage.drops.map((drop) => (
            <li key={drop.reason} className="flex flex-wrap items-baseline gap-x-4 gap-y-0.5 py-1.5">
              <span className="w-16 shrink-0 text-right text-sm text-fg tabular-nums">
                {drop.count.toLocaleString()}
              </span>
              <span title={drop.reason} className="min-w-0 text-sm break-words text-fg-2">
                {plain(drop.reason)}
              </span>
              {drop.note === "" ? null : (
                <span className="min-w-0 text-xs break-words text-fg-3">
                  {withCode(drop.note, `${drop.reason}:note`)}
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
      {stage.run_scoped_attribution == null ? null : (
        <p className="text-xs text-fg-3">
          This run only ·{" "}
          {Object.entries(stage.run_scoped_attribution)
            .map(([key, value]) => `${key} ${String(value)}`)
            .join(" · ")}
        </p>
      )}
    </li>
  );
}

export function StepsPanel({ funnel }: { funnel: RunFunnel }) {
  /* `stage_durations` names its own stages, and the two lists agree only by convention: a stage the
   * timer never marked has no duration, so this is a lookup and not a zip. */
  const durations = new Map(
    (funnel.stage_durations ?? []).map((row) => [row.name, row.seconds] as const),
  );
  return (
    <Panel
      title="Steps"
      end={
        <span className="text-sm text-fg-2">
          {funnel.reconciles ? "Counts add up" : "Counts do not add up"}
        </span>
      }
    >
      <ol className="divide-y divide-divider">
        {funnel.stages.map((stage) => (
          <Stage key={stage.name} stage={stage} seconds={durations.get(stage.name)} />
        ))}
      </ol>
    </Panel>
  );
}

function Grid({ cells }: { cells: [string, ReactNode][] }) {
  return (
    <dl className="grid grid-cols-[repeat(auto-fit,minmax(8rem,1fr))] gap-x-6 gap-y-4">
      {cells.map(([label, value]) => (
        <div key={label} className="flex min-w-0 flex-col gap-1">
          <dt className="text-xs text-fg-3">{label}</dt>
          <dd className="text-base text-fg tabular-nums">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

/** The final review. Its own panel on the overview, and the head of the review view. */
export function ReviewPanel({ funnel }: { funnel: RunFunnel }) {
  /* An artifact older than the review omits the key, which says the same as a review that never
   * ran: both are said in words, not as a block of zeros. */
  const gate = funnel.gate as RunFunnel["gate"] | undefined;
  if (gate == null || !gate.instrumented) {
    return (
      <Panel title="Final review">
        <p className="text-sm text-fg-2">
          Not measured. No review ran over this run&apos;s jobs, which is not the same as judging
          none.
        </p>
      </Panel>
    );
  }
  const skipped = gate.failed_open_batches ?? 0;
  return (
    <Panel title="Final review">
      <Grid
        cells={[
          ["Judged", count(gate.judged)],
          ["Eligible", count(gate.eligible)],
          ["Ineligible", count(gate.ineligible)],
          ["Uncertain", count(gate.uncertain)],
          ["Batches skipped", count(gate.failed_open_batches)],
        ]}
      />
      {/* Said in words as well as numbers: a skipped batch is the one count that changes what the
          reader does with these jobs. */}
      {skipped > 0 ? (
        <p className="text-sm text-fg">
          {skipped.toLocaleString()} {skipped === 1 ? "batch was" : "batches were"} not reviewed.
          Any of those jobs that were delivered have no second review.
        </p>
      ) : null}
    </Panel>
  );
}

export function CoveragePanel({ funnel }: { funnel: RunFunnel }) {
  /* A funnel is read off disk unchanged, so its shape follows the file's age: an older one has no
   * coverage block. */
  const coverage = funnel.coverage as RunFunnel["coverage"] | undefined;
  if (coverage == null) return null;
  const fraction = (value: number | null) => (value == null ? NOT_RECORDED : formatFraction(value));
  return (
    <Panel title="Résumé coverage">
      <Grid
        cells={[
          ["Jobs measured", count(coverage.leads_measured)],
          ["With a coverage figure", count(coverage.leads_with_fraction)],
          ["Mean", fraction(coverage.mean_fraction)],
          ["Median", fraction(coverage.median_fraction)],
        ]}
      />
      <div className="flex flex-col gap-1">
        <span className="text-xs text-fg-3">Most-missed terms</span>
        <span className="text-sm text-fg-2">
          {coverage.top_missing.length === 0
            ? "None"
            : coverage.top_missing.map((item) => `${item.term} (${String(item.count)})`).join(", ")}
        </span>
      </div>
    </Panel>
  );
}

type Lane = RunFunnel["lanes"][number];

export function LanesPanel({ funnel }: { funnel: RunFunnel }) {
  /* A lane ADDS to the corpus, so it is not a step. `[]` is a run with no lane; a missing key is a
   * file older than the block. Outcome counts are printed whole, zeros included: dropping the empty
   * ones turns a measured zero back into an absence. */
  const lanes = funnel.lanes as RunFunnel["lanes"] | undefined;
  if (lanes == null || lanes.length === 0) return null;
  const seconds = (value: number | null) => (value == null ? "Not measured" : formatSeconds(value));
  const cols: Col<Lane>[] = [
    {
      head: "Source",
      row: true,
      cell: (lane) => (
        <>
          {lane.name}
          {lane.is_silent_outage ? (
            <span className="ml-2 rounded-sm border border-fg-2 px-2 py-0.5 text-xs text-fg">
              Silent outage
            </span>
          ) : null}
        </>
      ),
    },
    { head: "Tried", num: true, same: (l) => l.attempted, cell: (l) => l.attempted.toLocaleString() },
    { head: "Resolved", num: true, same: (l) => l.resolved, cell: (l) => l.resolved.toLocaleString() },
    { head: "Admitted", num: true, same: (l) => l.admitted.length, cell: (l) => l.admitted.length.toLocaleString() },
    { head: "Refused", num: true, same: (l) => l.refused.length, cell: (l) => l.refused.length.toLocaleString() },
    { head: "Fetch", num: true, same: (l) => l.fetch_seconds, cell: (l) => seconds(l.fetch_seconds) },
    { head: "Apply", num: true, same: (l) => l.apply_seconds, cell: (l) => seconds(l.apply_seconds) },
  ];
  return (
    <Panel title={`Extra sources (${lanes.length.toLocaleString()})`}>
      <DataTable label="Extra sources" rows={lanes} cols={cols} rowKey={(l) => l.name} />
      <Explain>
        <p>
          These sources add jobs, so they are not a step: their tries enter no step&apos;s count.
          Outcome counts are shown whole, zeros included.
        </p>
        {lanes.map((lane) => (
          <p key={lane.name}>
            {lane.name}:{" "}
            {Object.entries(lane.counts)
              .map(([outcome, n]) => `${outcome} ${n.toLocaleString()}`)
              .join(" · ")}
          </p>
        ))}
      </Explain>
    </Panel>
  );
}

const PAGE = 50;

type BoardColumn = {
  heading: string;
  numeric: boolean;
  value: (source: RunFunnel["sources"][number]) => string | number | null;
};

const BOARD_COLUMNS: BoardColumn[] = [
  { heading: "Provider", numeric: false, value: (s) => s.provider },
  { heading: "Board", numeric: false, value: (s) => s.board_slug },
  { heading: "Source", numeric: false, value: (s) => s.company_source },
  { heading: "Open", numeric: true, value: (s) => s.open_postings },
  { heading: "Unique", numeric: true, value: (s) => s.unique },
  { heading: "Assisted", numeric: true, value: (s) => s.assisted },
  { heading: "Eligible", numeric: true, value: (s) => s.eligible },
  { heading: "Jobs", numeric: true, value: (s) => s.leads },
];

export function BoardsPanel({ funnel }: { funnel: RunFunnel }) {
  const [filter, setFilter] = useState("");
  const [page, setPage] = useState(0);
  const all = funnel.sources;
  // The reader arrives knowing which board they came for: match the three naming columns only.
  const needle = filter.trim().toLowerCase();
  const shown =
    needle === ""
      ? all
      : all.filter((source) =>
          [source.provider, source.board_slug, source.company_source].some((field) =>
            field.toLowerCase().includes(needle),
          ),
        );
  const last = Math.max(0, Math.ceil(shown.length / PAGE) - 1);
  const at = Math.min(page, last);
  const slice = shown.slice(at * PAGE, (at + 1) * PAGE);
  // A column that says the same on every board tells nothing. Decided over all boards, so the
  // columns do not jump while the reader types.
  const columns = BOARD_COLUMNS.filter(
    (column) => all.length < 2 || new Set(all.map(column.value)).size > 1,
  );
  return (
    <Panel
      title="Boards"
      end={
        <input
          type="search"
          aria-label="Filter boards"
          value={filter}
          onChange={(event) => {
            setFilter(event.target.value);
            setPage(0);
          }}
          placeholder="Provider, board or source"
          className="h-8 w-52 rounded-sm border border-control bg-bg px-3 text-sm text-fg"
        />
      }
    >
      <div className="-mx-3 overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr>
              {columns.map((column) => (
                <th key={column.heading} className={column.numeric ? right : left}>
                  {column.heading}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-divider">
            {slice.map((source) => (
              <tr key={`${source.provider}:${source.board_slug}`} className="h-10">
                {columns.map((column) => {
                  const value = column.value(source);
                  return (
                    <td
                      key={column.heading}
                      className={`px-3 py-2 ${column.numeric ? "text-right tabular-nums text-fg-2" : "text-fg"}`}
                    >
                      {value === null ? (
                        <span title={NOT_RECORDED}>
                          —<span className="sr-only">{NOT_RECORDED}</span>
                        </span>
                      ) : typeof value === "number" ? (
                        value.toLocaleString()
                      ) : (
                        value
                      )}
                    </td>
                  );
                })}
              </tr>
            ))}
            {slice.length > 0 ? null : (
              <tr>
                <td colSpan={Math.max(1, columns.length)} className="px-3 py-3 text-sm text-fg-2">
                  No board matches that filter.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <div className="-mx-6 -mb-6">
        <Pager page={at} pageSize={PAGE} total={shown.length} onPage={setPage} />
      </div>
    </Panel>
  );
}

/** The run's own counts. A count nobody recorded is left out and said once, never printed as 0. */
export function RunSummaryPanel({ run }: { run: RunSummary }) {
  const link = (value: number) => (
    <a
      href={`#/queue?run=${String(run.id)}`}
      className="underline underline-offset-4 hover:text-fg"
    >
      {value.toLocaleString()}
    </a>
  );
  const complete =
    run.boards_complete == null
      ? null
      : run.boards_attempted == null
        ? run.boards_complete.toLocaleString()
        : `${run.boards_complete.toLocaleString()} of ${run.boards_attempted.toLocaleString()}`;
  // A delivery or an upkeep run reads no boards: their counts are not missing, there are none.
  const boards: [string, ReactNode | null][] = run.boards_attempted === 0 ? [] : [
    ["Boards completed", complete],
    ["Partial boards", run.boards_partial?.toLocaleString() ?? null],
    ["Unchanged boards", run.boards_unchanged?.toLocaleString() ?? null],
    ...((run.boards_head ?? 0) > 0
      ? ([["Head-scanned boards", run.boards_head?.toLocaleString() ?? null]] as [string, ReactNode][])
      : []),
    ["Failed boards", run.boards_failed?.toLocaleString() ?? null],
    ["Jobs seen", run.postings_seen?.toLocaleString() ?? null],
  ];
  const made: [string, ReactNode | null][] = [
    ...boards,
    ["New jobs", run.new_count?.toLocaleString() ?? null],
    [resumesMade(run) === null ? "Jobs delivered" : "Résumés made", run.leads == null ? null : run.leads > 0 ? link(run.leads) : "0"],
  ];
  const cells: [string, ReactNode][] = [
    ...(run.finished === null ? ([["Status", "Running"]] as [string, ReactNode][]) : []),
    ...made.filter((cell): cell is [string, ReactNode] => cell[1] !== null),
  ];
  const missing = made.length - (cells.length - (run.finished === null ? 1 : 0));
  return (
    <Panel title="Run summary">
      <dl className="grid grid-cols-2 gap-x-6 gap-y-4 min-[1100px]:grid-cols-3">
        {cells.map(([label, value]) => (
          <div key={label} className="flex min-w-0 flex-col gap-1">
            <dt className="text-xs text-fg-3">{label}</dt>
            <dd
              className={`text-base tabular-nums ${label === "Failed boards" && (run.boards_failed ?? 0) > 0 ? "text-fg" : "text-fg-2"}`}
            >
              {value}
            </dd>
          </div>
        ))}
      </dl>
      {run.boards_attempted === 0 ? (
        <p className="text-sm text-fg-3">This run read no boards.</p>
      ) : null}
      {missing > 0 ? (
        <p className="text-sm text-fg-3">
          {missing.toLocaleString()} {missing === 1 ? "count was" : "counts were"} not recorded.
        </p>
      ) : null}
    </Panel>
  );
}
