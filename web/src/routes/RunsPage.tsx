import type { ReactNode } from "react";
import { useEffect, useRef, useState } from "react";

import { getFunnel, getRuns } from "../api/client";
import { RunTrends } from "../components/RunTrends";
import { BoardHealth } from "../components/BoardHealth";
import { BuildEconomics } from "../components/BuildEconomics";
import type { FunnelStage, RunFunnel, RunSummary } from "../api/types";
import { CompanionHistory } from "../components/CompanionHistory";
import { CompanyHiring } from "../components/CompanyHiring";
import { GapsPanel } from "../components/GapsPanel";
import { JudgeAgreementPanel } from "../components/JudgeAgreementPanel";
import { NearMissPanel } from "../components/NearMissPanel";
import { RuleDispositions } from "../components/RuleDispositions";
import { RunProgress } from "../components/RunProgress";
import { SourceYield } from "../components/SourceYield";
import { StoreHygiene } from "../components/StoreHygiene";
import { formatFraction, formatTimestamp } from "../lib/format";
import {
  nightKind,
  runVerdict,
  VERDICT_LABEL,
  type FunnelView,
  type TodoTarget,
  type VerdictKind,
} from "../lib/runVerdict";

/** A count the record may not hold. `null` is "nobody measured it", never a zero. */
const NOT_RECORDED = "not recorded";
function count(value: number | null | undefined): string {
  return value == null ? NOT_RECORDED : value.toLocaleString();
}
function fraction(value: number | null): string {
  return value == null ? NOT_RECORDED : formatFraction(value);
}

/*
 * Stage and drop notes are the decision log speaking to an engineer: "The stage D-016 exists
 * for: …", "D-006's silent degrade", with literal backticks around the identifiers. Two small
 * splitters render that as prose instead of as a paste.
 *
 * Deliberately NOT a markdown library. Backtick spans are the only markup these notes contain,
 * a dependency for that is the wrong trade in a bundle served off localhost, and a general
 * renderer would also interpret the `*` and `_` that appear in identifiers.
 */

/** `\`code\`` spans become `<code>`; everything else is text, never markup. */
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

/**
 * The first sentence, and the rest. These notes lead with the answer and follow with the
 * argument, so the split is where the card stops being a readout and starts being a rationale.
 * A note with no sentence break is entirely first sentence and gets no disclosure.
 */
function splitFirstSentence(note: string): [string, string] {
  const match = /^(.*?[.!?])\s+(\S.*)$/s.exec(note);
  if (match === null) return [note, ""];
  return [match[1] ?? note, match[2] ?? ""];
}

/** A stage's wall clock. One decimal, tabular, in seconds throughout — the durations run from
 * fractions of a second to tens of minutes and a mixed unit makes two of them incomparable. */
function formatSeconds(seconds: number): string {
  return `${seconds.toFixed(1)} s`;
}

function StageNote({ name, note }: { name: string; note: string }) {
  const [lead, rest] = splitFirstSentence(note);
  return (
    <div className="mt-1">
      <p className="text-xs text-fg-3">{withCode(lead, `${name}:note`)}</p>
      {rest === "" ? null : (
        <details>
          <summary className="flex min-h-11 cursor-pointer items-center label-micro text-fg-3 transition-colors duration-150 ease-in-out hover:text-fg-2">
            why
          </summary>
          <p className="pb-1 text-xs text-fg-3">{withCode(rest, `${name}:why`)}</p>
        </details>
      )}
    </div>
  );
}

function StageCard({
  stage,
  last,
  seconds,
}: {
  stage: FunnelStage;
  last: boolean;
  seconds: number | undefined;
}) {
  return (
    <li className="relative pl-6">
      {/* The connector. Decorative only: it carries no meaning that is not also in the text. */}
      {last ? null : (
        <span
          aria-hidden="true"
          className="absolute top-3 left-[0.3125rem] h-full w-px bg-divider"
        />
      )}
      <span
        aria-hidden="true"
        className="absolute top-2.5 left-0 size-2.5 rounded-full border border-control bg-bg"
      />

      <div className="rounded-md border border-divider bg-surface p-3">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <h3 className="text-sm text-fg">{stage.name}</h3>
          {seconds === undefined ? null : (
            <p className="text-sm text-fg-2 tabular-nums">{formatSeconds(seconds)}</p>
          )}
          {stage.instrumented ? (
            <p className="text-sm text-fg-2 tabular-nums">
              {count(stage.entered)} entered {"→"} {count(stage.advanced)} advanced
            </p>
          ) : (
            <p className="text-sm text-fg-2">
              not instrumented — this stage reported nothing, which is not the same as measuring
              zero
            </p>
          )}
          {stage.derived ? (
            <span
              className="rounded-sm border border-control px-1.5 py-0.5 label-micro text-fg-2"
              title="One drop bucket is the remainder of the others, so this stage balances by construction. Bookkeeping, not evidence."
            >
              derived · bookkeeping
            </span>
          ) : null}
          {stage.reconciled === false ? (
            <span className="rounded-sm border border-fg-2 px-1.5 py-0.5 label-micro text-fg">
              does not reconcile
            </span>
          ) : null}
        </div>

        {stage.note === "" ? null : <StageNote name={stage.name} note={stage.note} />}

        {!stage.instrumented ? null : stage.drops.length === 0 ? (
          <p className="mt-2 text-xs text-fg-3">no drops recorded at this stage</p>
        ) : (
          <ul className="mt-2 divide-y divide-divider">
            {stage.drops.map((drop) => (
              <li key={drop.reason} className="flex flex-wrap items-baseline gap-x-3 gap-y-0.5 py-1">
                <span className="w-24 shrink-0 text-right text-sm text-fg tabular-nums">
                  {drop.count.toLocaleString()}
                </span>
                <span className="min-w-0 text-sm break-words text-fg-2">{drop.reason}</span>
                {drop.note === "" ? null : (
                  // Shown whole: a drop note is one clause, and hiding half of it would cost more
                  // than it saves. Its backticks are still backticks.
                  <span className="min-w-0 text-xs break-words text-fg-3">
                    {withCode(drop.note, `${drop.reason}:note`)}
                  </span>
                )}
              </li>
            ))}
          </ul>
        )}

        {stage.run_scoped_attribution == null ? null : (
          <p className="mt-2 text-xs text-fg-3">
            run-scoped attribution ·{" "}
            {Object.entries(stage.run_scoped_attribution)
              .map(([key, value]) => `${key} ${String(value)}`)
              .join(" · ")}
          </p>
        )}
      </div>
    </li>
  );
}

function GateBand({ funnel }: { funnel: RunFunnel }) {
  /*
   * The T42 final gate: the only thing on this page that says whether the delivered slate was
   * judged at all, and STATE's own check for a run ("judged > 0, fatal absent") could not be read
   * off this page before it existed.
   *
   * An artifact older than the gate omits the key entirely, which is the same statement as a run
   * whose gate was never armed — both are answered in words rather than as a block of zeros, the
   * convention `gate_to_dict` goes out of its way to keep on the wire.
   */
  const gate = funnel.gate as RunFunnel["gate"] | undefined;
  if (gate == null || !gate.instrumented) {
    return (
      <section aria-label="Final eligibility gate">
        <span className="label-micro text-fg-3">final gate</span>
        <p className="mt-1 text-sm text-fg-2">
          not instrumented — no judge ran over this run&apos;s slate, which is not the same as
          judging nothing
        </p>
      </section>
    );
  }
  const failedOpen = gate.failed_open_batches ?? 0;
  const cells: [string, string, boolean][] = [
    ["judged", count(gate.judged), false],
    ["eligible", count(gate.eligible), false],
    ["ineligible", count(gate.ineligible), false],
    ["uncertain", count(gate.uncertain), false],
    ["failed open", count(gate.failed_open_batches), failedOpen > 0],
  ];
  return (
    <section aria-label="Final eligibility gate" className="flex flex-col">
      <dl className="flex flex-wrap items-stretch gap-x-6 gap-y-3">
        {cells.map(([label, value, emphasis]) => (
          <div key={label} className="flex min-w-28 flex-col gap-1">
            <dt className="label-micro text-fg-3">{label}</dt>
            <dd className={`text-lg tabular-nums ${emphasis ? "text-fg" : "text-fg-2"}`}>
              {value}
            </dd>
          </div>
        ))}
      </dl>
      {/* Said in words as well as weighted. A fail-open batch is the one number here that changes
          what the reader does with the leads, and weight alone would carry the whole signal. */}
      {failedOpen > 0 ? (
        <p className="mt-1.5 text-sm text-fg-2">
          {count(failedOpen)} {failedOpen === 1 ? "batch" : "batches"} failed open — those
          leads were delivered without a judge verdict.
        </p>
      ) : null}
    </section>
  );
}

function CoverageBand({ funnel }: { funnel: RunFunnel }) {
  /*
   * Unlike every other payload on this page, a funnel is read straight off DISK and passed through
   * unchanged, so its shape follows the artifact's AGE, not the API's version — older runs predate
   * both `coverage` and `run_scoped_attribution`. Only `RUNS_LIMIT = 20` keeps those artifacts out
   * of the selector today, and that constant was not chosen for this reason.
   */
  const coverage = funnel.coverage as RunFunnel["coverage"] | undefined;
  if (coverage == null) return null;
  const cells: [string, string][] = [
    ["leads measured", count(coverage.leads_measured)],
    ["with a fraction", count(coverage.leads_with_fraction)],
    ["mean", fraction(coverage.mean_fraction)],
    ["median", fraction(coverage.median_fraction)],
  ];
  return (
    <section
      aria-label="Résumé coverage"
      className="flex flex-wrap items-stretch gap-x-6 gap-y-3"
    >
      {cells.map(([label, value]) => (
        <div key={label} className="flex min-w-28 flex-col gap-1">
          <span className="label-micro text-fg-3">{label}</span>
          <span className="text-lg text-fg-2 tabular-nums">{value}</span>
        </div>
      ))}
      <div className="flex flex-1 flex-col gap-1">
        <span className="label-micro text-fg-3">most-missed terms</span>
        <span className="text-sm text-fg-2">
          {coverage.top_missing.length === 0
            ? "none"
            : coverage.top_missing
                .map((item) => `${item.term} (${String(item.count)})`)
                .join(", ")}
        </span>
      </div>
    </section>
  );
}

function LanesAccordion({ funnel }: { funnel: RunFunnel }) {
  /*
   * The JD-acquisition lanes. Deliberately not a funnel stage — a lane ADDS to the corpus, so its
   * attempts enter no stage's `entered` — which is exactly why nothing on this page showed them.
   *
   * `[]` is a run with no lane and renders nothing; `undefined` is an artifact older than the
   * block. The ten `counts` keys are printed WHOLE, zeros included: dropping the empty ones turns
   * a measured zero back into an absence, which is the confusion the catalog exists to end.
   */
  const lanes = funnel.lanes as RunFunnel["lanes"] | undefined;
  if (lanes == null || lanes.length === 0) return null;
  const headings = ["lane", "attempted", "resolved", "admitted", "refused", "fetch", "apply"];
  return (
    <section aria-label="Lanes">
      <h3 className="mb-2 text-sm font-semibold text-fg">Lanes ({lanes.length.toLocaleString()})</h3>
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="label-micro text-fg-3">
              {headings.map((heading) => (
                <th key={heading} className="px-3 py-2 text-left font-normal">
                  {heading}
                </th>
              ))}
            </tr>
          </thead>
          {lanes.map((lane) => (
            // One `tbody` per lane, so the outcome catalog stays attached to the row it belongs to
            // and the divider falls between lanes rather than between a lane and its own counts.
            <tbody key={lane.name} className="divide-y divide-divider border-t border-divider">
              <tr>
                <td className="px-3 py-1.5 text-fg">
                  {lane.name}
                  {lane.is_silent_outage ? (
                    <span className="ml-2 rounded-sm border border-fg-2 px-1.5 py-0.5 label-micro text-fg">
                      silent outage
                    </span>
                  ) : null}
                </td>
                <td className="px-3 py-1.5 text-fg-2 tabular-nums">
                  {lane.attempted.toLocaleString()}
                </td>
                <td className="px-3 py-1.5 text-fg tabular-nums">
                  {lane.resolved.toLocaleString()}
                </td>
                <td className="px-3 py-1.5 text-fg-2 tabular-nums">
                  {lane.admitted.length.toLocaleString()}
                </td>
                <td className="px-3 py-1.5 text-fg-2 tabular-nums">
                  {lane.refused.length.toLocaleString()}
                </td>
                <td className="px-3 py-1.5 text-fg-2 tabular-nums">
                  {lane.fetch_seconds == null ? NOT_RECORDED : formatSeconds(lane.fetch_seconds)}
                </td>
                <td className="px-3 py-1.5 text-fg-2 tabular-nums">
                  {lane.apply_seconds == null ? NOT_RECORDED : formatSeconds(lane.apply_seconds)}
                </td>
              </tr>
              <tr>
                <td colSpan={headings.length} className="px-3 pb-2 text-xs text-fg-3">
                  {Object.entries(lane.counts)
                    .map(([outcome, count]) => `${outcome} ${count.toLocaleString()}`)
                    .join(" · ")}
                </td>
              </tr>
            </tbody>
          ))}
        </table>
      </div>
    </section>
  );
}

function BoardsAccordion({ funnel }: { funnel: RunFunnel }) {
  const [filter, setFilter] = useState("");
  // 670 rows on a live run, and the reader arrives knowing which board they came for. Matched
  // against the three identifying columns only — a number is found by reading the row, not by
  // typing it.
  const needle = filter.trim().toLowerCase();
  const shown =
    needle === ""
      ? funnel.sources
      : funnel.sources.filter((source) =>
          [source.provider, source.board_slug, source.company_source].some((field) =>
            field.toLowerCase().includes(needle),
          ),
        );
  return (
    <section aria-label="Boards">
      <h3 className="mb-2 text-sm font-semibold text-fg">
        Boards ({funnel.sources.length.toLocaleString()})
      </h3>
      <label className="flex flex-wrap items-center gap-3 pb-2">
        <span className="label-micro text-fg-3">filter</span>
        <input
          type="search"
          value={filter}
          onChange={(event) => {
            setFilter(event.target.value);
          }}
          placeholder="provider, board or source"
          className="min-h-11 min-w-64 rounded-sm border border-control bg-bg px-3 text-sm text-fg transition-colors duration-150 ease-in-out hover:border-fg-2"
        />
        {needle === "" ? null : (
          <span className="text-sm text-fg-2 tabular-nums">
            {shown.length.toLocaleString()} of {funnel.sources.length.toLocaleString()}
          </span>
        )}
      </label>
      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="label-micro text-fg-3">
              {["provider", "board", "source", "open", "unique", "assisted", "eligible", "leads"].map(
                (heading) => (
                  <th key={heading} className="px-3 py-2 text-left font-normal">
                    {heading}
                  </th>
                ),
              )}
            </tr>
          </thead>
          <tbody className="divide-y divide-divider">
            {shown.map((source) => (
              <tr key={`${source.provider}:${source.board_slug}`}>
                <td className="px-3 py-1.5 text-fg-2">{source.provider}</td>
                <td className="px-3 py-1.5 text-fg">{source.board_slug}</td>
                <td className="px-3 py-1.5 text-fg-3">{source.company_source}</td>
                <td className="px-3 py-1.5 text-fg-2 tabular-nums">
                  {source.open_postings.toLocaleString()}
                </td>
                <td className="px-3 py-1.5 text-fg-2 tabular-nums">
                  {count(source.unique)}
                </td>
                <td className="px-3 py-1.5 text-fg-2 tabular-nums">
                  {count(source.assisted)}
                </td>
                <td className="px-3 py-1.5 text-fg-2 tabular-nums">
                  {source.eligible.toLocaleString()}
                </td>
                <td className="px-3 py-1.5 text-fg tabular-nums">
                  {source.leads.toLocaleString()}
                </td>
              </tr>
            ))}
            {shown.length > 0 ? null : (
              <tr>
                <td colSpan={8} className="px-3 py-2 text-sm text-fg-2">
                  no board matches that filter
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}

/**
 * How a run reads in the picker. `finished_at` NULL means only that nothing ever CLOSED the row
 * (`store/queries.finish_run`) — in flight, killed, or a standalone lane that raised — so
 * "running" is the narrowest true thing to say, and the status column says the same word for all
 * three. Before this, such a run printed its START time in the FINISH position with no marker.
 */
function runLabel(run: RunSummary): string {
  if (run.finished === null) {
    return `${run.id} · started ${formatTimestamp(run.started)} · running`;
  }
  return `${run.id} · ${formatTimestamp(run.finished)} · ${run.status ?? "unknown"}`;
}


function RunsNotice({
  title,
  body,
  actions,
}: {
  title: string;
  body: string;
  actions: { label: string; onClick: () => void }[];
}) {
  return (
    <section role="alert" className="rounded-md border border-frame bg-surface p-6">
      <h2 className="text-base text-fg">{title}</h2>
      <p className="mt-1 text-sm text-fg-2">{body}</p>
      {actions.length === 0 ? null : (
        <div className="mt-4 flex flex-wrap gap-2">
          {actions.map((action, index) => (
            <button
              key={action.label}
              type="button"
              onClick={action.onClick}
              className={`min-h-11 rounded-sm px-4 text-sm transition-colors duration-150 ease-in-out ${
                index === 0
                  ? "bg-primary text-on-primary hover:bg-primary-strong"
                  : "text-fg-2 underline underline-offset-4 hover:text-fg"
              }`}
            >
              {action.label}
            </button>
          ))}
        </div>
      )}
    </section>
  );
}

/** Duck-typed rather than `instanceof ApiError`: this page is tested against a client mock that
 *  exports no class, and the status is the only part of the error this decision reads. */
function isNotFound(caught: unknown): boolean {
  return typeof caught === "object" && caught !== null && "status" in caught && caught.status === 404;
}

/**
 * Whether a funnel record has every part the page reads. The server passes the stored file through
 * unchanged, so a file from an older writer or a cut-off one is a real input, and a missing array
 * would otherwise throw inside the render. `null` is allowed where the type allows it: that is an
 * artifact older than a measurement saying so, not a hole.
 */
function isDrawable(funnel: unknown): funnel is RunFunnel {
  if (typeof funnel !== "object" || funnel === null) return false;
  const record = funnel as Record<string, unknown>;
  const coverage = record["coverage"];
  return (
    Array.isArray(record["stages"]) &&
    Array.isArray(record["errors"]) &&
    Array.isArray(record["sources"]) &&
    Array.isArray(record["lanes"]) &&
    typeof coverage === "object" &&
    coverage !== null &&
    Array.isArray((coverage as Record<string, unknown>)["top_missing"])
  );
}

/** How many older runs the page will try before it stops looking for one that has a funnel. A
 *  bound, so a store where none has one costs a handful of fast 404s and not a walk of the table. */
const FALLBACK_LOOKBACK = 12;

type FunnelState =
  | { kind: "loading" }
  | { kind: "ready"; funnel: RunFunnel }
  /** The run is listed but no funnel record is stored for it. NOT a failure of the request. */
  | { kind: "absent" }
  /** A funnel file came back but lacks parts the page reads (an older writer, or a truncated
   *  file). Drawing it would throw; it is told apart from "absent" so the words are right. */
  | { kind: "unusable" }
  | { kind: "failed" };

type QuestionKey = "summary" | "path" | "boards" | "judge" | "sources" | "trends" | "store";

/** Each drill-down is a question the reader may have, said as one line. */
const QUESTIONS: { key: QuestionKey; title: string; label?: string; needsFunnel: boolean }[] = [
  { key: "summary", title: "What did this run count?", label: "Run summary", needsFunnel: false },
  { key: "path", title: "What happened to the jobs, step by step?", needsFunnel: true },
  { key: "boards", title: "Which boards did it read?", needsFunnel: true },
  { key: "judge", title: "Did the independent review agree with the rules?", needsFunnel: true },
  { key: "sources", title: "Where do my jobs come from?", needsFunnel: true },
  { key: "trends", title: "Is it getting better or worse?", needsFunnel: false },
  { key: "store", title: "Is the store healthy?", needsFunnel: false },
];

const GLYPH: Record<VerdictKind, string> = {
  worked: "\u2713",
  gaps: "\u25B2",
  failed: "\u2715",
  running: "\u2026",
  did_not_run: "\u2013",
  unknown: "?",
};
const NIGHT_WORD: Record<VerdictKind, string> = { ...VERDICT_LABEL, gaps: "With gaps" };

/** The night a run belongs to, as a short date. */
function nightDate(run: RunSummary): string {
  const at = run.finished ?? run.started;
  const when = at === null ? Number.NaN : Date.parse(at);
  return Number.isNaN(when)
    ? NOT_RECORDED
    : new Date(when).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function RunSummaryBlock({ run }: { run: RunSummary }) {
  const cells: [string, ReactNode, boolean][] = [
    ...(run.finished === null ? ([["status", "running", false]] as [string, ReactNode, boolean][]) : []),
    ["Boards completed", `${count(run.boards_complete)} / ${count(run.boards_attempted)}`, false],
    ["Partial boards", count(run.boards_partial), false],
    ["Unchanged boards", count(run.boards_unchanged), false],
    // T340: shown only once a head scan has run, so a run without one reads as before.
    ...((run.boards_head ?? 0) > 0
      ? ([["Head-scanned boards", count(run.boards_head ?? null), false]] as [string, ReactNode, boolean][])
      : []),
    // The ONE cell in this row whose value changes what you should do about the run.
    ["Failed boards", count(run.boards_failed), (run.boards_failed ?? 0) > 0],
    ["Postings seen", count(run.postings_seen), false],
    ["New postings", count(run.new_count), false],
    // The run's jobs are a QUERY the other page can answer. Hash-routed, so the loopback server
    // still needs no SPA fallback.
    [
      "Jobs delivered",
      (run.leads ?? 0) > 0 ? (
        <a
          href={`#/queue?run=${String(run.id)}`}
          className="underline underline-offset-4 transition-colors duration-150 ease-in-out hover:text-fg"
        >
          {count(run.leads)}
        </a>
      ) : (
        count(run.leads)
      ),
      false,
    ],
  ];
  return (
    <dl className="flex flex-wrap gap-x-6 gap-y-3">
      {cells.map(([label, value, emphasis]) => (
        <div key={label} className="flex min-w-28 flex-col gap-1">
          <dt className="label-micro text-fg-3">{label}</dt>
          <dd className={`text-lg tabular-nums ${emphasis ? "font-semibold text-fg" : "text-fg-2"}`}>
            {value}
          </dd>
        </div>
      ))}
    </dl>
  );
}

export function RunsPage() {
  const [runs, setRuns] = useState<RunSummary[] | null>(null);
  const [runsFailed, setRunsFailed] = useState(false);
  const [runId, setRunId] = useState<number | null>(null);
  const [state, setState] = useState<FunnelState>({ kind: "loading" });
  /*
   * Set while the PAGE is choosing the run — the opening load — and cleared the moment the reader
   * picks one. Run 529 was a résumé re-render, which writes a run row and no funnel; opening the
   * page on it meant the first thing shown was an error, with the real runs a menu away. While
   * this is set, a run with no stored funnel hands over to the next older one instead.
   */
  const [choosing, setChoosing] = useState(true);
  /* The run the page skipped past, so the reader is told what was left out and not just shown a
     different run than the newest in the list. */
  const [skipped, setSkipped] = useState<number | null>(null);
  const [attempt, setAttempt] = useState(0);
  /* The questions that are open. Each mounts its panels only while it is. */
  const [openQ, setOpenQ] = useState<ReadonlySet<QuestionKey>>(new Set());
  const focusQ = useRef<QuestionKey | null>(null);
  useEffect(() => {
    if (focusQ.current !== null) {
      document.getElementById(`question-${focusQ.current}`)?.focus();
      focusQ.current = null;
    }
  }, [openQ]);

  useEffect(() => {
    let live = true;
    void getRuns()
      .then((response) => {
        if (!live) return;
        setRuns(response.runs);
        setRunId(response.runs[0]?.id ?? null);
        setChoosing(true);
        setSkipped(null);
      })
      .catch(() => {
        if (live) setRunsFailed(true);
      });
    return () => {
      live = false;
    };
  }, [attempt]);

  useEffect(() => {
    if (runId === null) return;
    let live = true;
    /* This run has no funnel the page can draw — none stored, or one it cannot read. While the
       page is still choosing the run, hand over to the next older one; otherwise say which. */
    const passOver = (kind: "absent" | "unusable") => {
      const list = runs ?? [];
      const index = list.findIndex((run) => run.id === runId);
      const next = list[index + 1];
      if (choosing && next !== undefined && index + 1 < FALLBACK_LOOKBACK) {
        setSkipped((current) => current ?? runId);
        setState({ kind: "loading" });
        setRunId(next.id);
        return;
      }
      setState({ kind });
    };
    void getFunnel(runId)
      .then((funnel) => {
        if (!live) return;
        if (isDrawable(funnel)) setState({ kind: "ready", funnel });
        else passOver("unusable");
      })
      .catch((caught: unknown) => {
        if (!live) return;
        if (!isNotFound(caught)) {
          setState({ kind: "failed" });
          return;
        }
        passOver("absent");
      });
    return () => {
      live = false;
    };
    // `runs` and `choosing` are read to decide where to go on a 404 and are not triggers: the run
    // list only changes with `attempt`, which also resets `runId`.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [runId, attempt]);

  /* "Show the newest run that has a funnel" — the same walk the opening load does, on request. */
  const showNewestWithFunnel = () => {
    setChoosing(true);
    setSkipped(null);
    setState({ kind: "loading" });
    setRunId(runs?.[0]?.id ?? null);
    setAttempt((current) => current + 1);
  };

  const funnel = state.kind === "ready" ? state.funnel : null;
  const selected = runs?.find((run) => run.id === runId) ?? null;
  /* `stage_durations` names its own stages, and the two lists agree only by convention — a stage
   * the timer never marked simply has no duration, which is why this is a lookup and not a zip. */
  const durations = new Map(
    (funnel?.stage_durations ?? []).map((row) => [row.name, row.seconds] as const),
  );

  const funnelView: FunnelView =
    funnel !== null
      ? funnel
      : state.kind === "ready"
        ? "loading"
        : state.kind;
  const verdict =
    selected === null
      ? null
      : runVerdict({
          run: selected,
          funnel: funnelView,
          newest: runs?.[0]?.id === selected.id,
          now: new Date(),
        });
  const toggleQ = (key: QuestionKey, on: boolean) => {
    setOpenQ((current) => {
      const next = new Set(current);
      if (on) next.add(key);
      else next.delete(key);
      return next;
    });
    if (on) focusQ.current = key;
  };
  const openTarget = (target: TodoTarget) => {
    toggleQ(target === "path" ? "path" : target, true);
  };
  /* Questions that need a stored funnel are offered only when there is one. */
  const questions = QUESTIONS.filter((q) => !q.needsFunnel || funnel !== null);
  const opened = questions.filter((q) => openQ.has(q.key));
  const showErrors = funnel !== null && (funnel.fatal != null || funnel.errors.length > 0);
  const panel = "rounded-md border border-frame bg-surface p-6";

  return (
    <div className="flex flex-col gap-6">
      <h1 className="page-title">Runs</h1>
      <div className="grid items-start gap-6 min-[1400px]:grid-cols-[minmax(0,56rem)_minmax(0,1fr)]">
        <div className="flex min-w-0 flex-col gap-6">
          <RunProgress />
          {runsFailed ? (
            <RunsNotice
              title="The run list could not be loaded."
              body="Your jobs are unaffected. This is the pipeline's own history, and it only reads from the store."
              actions={[
                {
                  label: "Try again",
                  onClick: () => {
                    setRunsFailed(false);
                    setAttempt((current) => current + 1);
                  },
                },
              ]}
            />
          ) : runs !== null && runs.length === 0 ? (
            <RunsNotice
              title="No runs are recorded yet."
              body="A run appears here once the pipeline has run at least once."
              actions={[]}
            />
          ) : verdict === null ? null : (
            <section aria-label="Verdict" className={`${panel} flex flex-col gap-4`}>
              <div>
                <h2 className="text-lg font-semibold text-fg">{verdict.label}</h2>
                <p className="mt-1 max-w-[75ch] text-base text-fg-2">{verdict.detail}</p>
              </div>
              {skipped === null ? null : (
                <p role="status" className="max-w-[75ch] text-sm text-fg-2">
                  Showing run {runId} — the newest run with a stored funnel. Run {skipped} is listed
                  but has none.
                </p>
              )}
              {funnel !== null && funnel.fatal != null ? (
                /* The reason, verbatim and selectable: it names the unaccounted posting ids, which
                   is the only part of a fatal a reader can act on. Mono because it is an artifact
                   string, not prose. */
                <p className="font-display text-sm break-words text-fg">{funnel.fatal}</p>
              ) : null}
              {showErrors && funnel.errors.length > 0 ? (
                <ul className="flex flex-col gap-1">
                  {funnel.errors.map((message, index) => (
                    // Keyed on position AND text: two identical errors are two errors, and a
                    // message-keyed list silently renders one of them.
                    <li key={`${String(index)}:${message}`} className="text-sm text-fg-2">
                      {message}
                    </li>
                  ))}
                </ul>
              ) : null}
              <div>
                <h3 className="text-sm font-semibold text-fg">What to do</h3>
                {verdict.todo.length === 0 ? (
                  <p className="mt-1 text-sm text-fg-2">Nothing to do.</p>
                ) : (
                  <ul className="mt-1 flex flex-col gap-1">
                    {verdict.todo.map((item) => (
                      <li key={item.text} className="text-sm text-fg-2">
                        {item.target === null ? (
                          item.text
                        ) : (
                          <button
                            type="button"
                            onClick={() => {
                              openTarget(item.target as TodoTarget);
                            }}
                            className="min-h-9 rounded-sm text-left underline underline-offset-4 hover:text-fg"
                          >
                            {item.text}
                          </button>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </section>
          )}

          {runs === null || runs.length === 0 ? null : (
            <section aria-label="Last nights" className={`${panel} flex flex-col gap-4`}>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <h2 className="text-sm font-semibold text-fg">Last nights</h2>
                <label className="flex items-center gap-2 text-sm text-fg-2">
                  Run
                  <select
                    value={runId ?? ""}
                    onChange={(event) => {
                      setChoosing(false);
                      setSkipped(null);
                      setState({ kind: "loading" });
                      setRunId(Number(event.target.value));
                    }}
                    className="min-h-9 max-w-xs rounded-sm border border-control bg-surface px-2 text-sm text-fg"
                  >
                    {runs.map((run) => (
                      <option key={run.id} value={run.id}>
                        {runLabel(run)}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              <ol className="grid grid-cols-7 gap-2">
                {runs.slice(0, 14).map((run) => {
                  const kind = nightKind(run);
                  return (
                    <li key={run.id}>
                      <button
                        type="button"
                        aria-pressed={run.id === runId}
                        onClick={() => {
                          setChoosing(false);
                          setSkipped(null);
                          setState({ kind: "loading" });
                          setRunId(run.id);
                        }}
                        className={`flex min-h-14 w-full flex-col items-start rounded-sm border px-2 py-1 text-left text-xs ${
                          run.id === runId ? "border-fg bg-surface-3" : "border-divider hover:bg-surface-2"
                        }`}
                      >
                        <span className="text-fg-3">{nightDate(run)}</span>
                        <span className="text-fg">
                          <span aria-hidden="true">{GLYPH[kind]} </span>
                          {NIGHT_WORD[kind]}
                        </span>
                      </button>
                    </li>
                  );
                })}
              </ol>
            </section>
          )}

          {state.kind === "absent" ? (
            <RunsNotice
              title={`No funnel is stored for run ${String(runId)}.`}
              body="The run is listed above, but the funnel breakdown for it is not on disk, so it cannot be shown. Nothing about your jobs depends on it."
              actions={[
                { label: "Show the newest run that has one", onClick: showNewestWithFunnel },
                {
                  label: "Try again",
                  onClick: () => {
                    setState({ kind: "loading" });
                    setAttempt((current) => current + 1);
                  },
                },
              ]}
            />
          ) : state.kind === "unusable" ? (
            <RunsNotice
              title={`The funnel for run ${String(runId)} can't be drawn.`}
              body="Its file is missing parts this page needs — it may have been written by an older version, or cut off — so it cannot be shown. Nothing about your jobs depends on it."
              actions={[
                { label: "Show the newest run that has one", onClick: showNewestWithFunnel },
                {
                  label: "Try again",
                  onClick: () => {
                    setState({ kind: "loading" });
                    setAttempt((current) => current + 1);
                  },
                },
              ]}
            />
          ) : state.kind === "failed" ? (
            <RunsNotice
              title="This run's details could not be loaded just now."
              body="The run list above is still current. The store may be busy; trying again usually works."
              actions={[
                {
                  label: "Try again",
                  onClick: () => {
                    setState({ kind: "loading" });
                    setAttempt((current) => current + 1);
                  },
                },
              ]}
            />
          ) : state.kind === "loading" && runs !== null && runs.length > 0 ? (
            <p role="status" className="text-sm text-fg-2">
              Loading the run&apos;s funnel record…
            </p>
          ) : null}

          {runs !== null && runs.length === 0 ? null : (
            <section aria-label="Questions" className={`${panel} flex flex-col gap-2`}>
              <h2 className="text-sm font-semibold text-fg">Questions</h2>
              <ul>
                {questions.map((q) => (
                  <li key={q.key}>
                    <button
                      type="button"
                      aria-expanded={openQ.has(q.key)}
                      onClick={() => {
                        toggleQ(q.key, !openQ.has(q.key));
                      }}
                      className="flex min-h-11 w-full items-center justify-between gap-4 rounded-sm px-2 text-left text-sm text-fg hover:bg-surface-2"
                    >
                      <span>{q.title}</span>
                      <span aria-hidden="true" className="text-xs text-fg-3">
                        {openQ.has(q.key) ? "Hide" : "Show"}
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </div>

        <div className="flex min-w-0 flex-col gap-6">
          {opened.length === 0 ? (
            <p className="rounded-md border border-frame bg-surface p-6 text-sm text-fg-3">
              Pick a question to see the detail.
            </p>
          ) : (
            opened.map((q) => (
              <section
                key={q.key}
                aria-label={q.label ?? q.title}
                className="rounded-md border border-frame bg-surface"
              >
                <div className="flex min-h-14 items-center justify-between gap-4 border-b border-frame px-6 py-3">
                  <h2
                    id={`question-${q.key}`}
                    tabIndex={-1}
                    className="text-sm font-semibold text-fg focus:outline-none"
                  >
                    {q.title}
                  </h2>
                  <button
                    type="button"
                    onClick={() => {
                      toggleQ(q.key, false);
                    }}
                    className="min-h-9 rounded-sm border border-control px-3 text-sm text-fg-2 hover:border-fg-2 hover:text-fg"
                  >
                    Close
                  </button>
                </div>
                <div className="flex flex-col gap-6 p-6">
                  {q.key === "summary" && selected !== null ? <RunSummaryBlock run={selected} /> : null}
                  {q.key === "path" && funnel !== null ? (
                    <>
                      <section aria-label="Run funnel">
                        <div className="mb-3 flex flex-wrap items-baseline gap-x-3 gap-y-1">
                          <h3 className="text-base font-semibold text-fg">Run funnel</h3>
                          <p className="text-sm text-fg-2">
                            {funnel.reconciles ? "Counts reconcile" : "Counts do not reconcile"}
                          </p>
                        </div>
                        <ol className="flex flex-col gap-3">
                          {funnel.stages.map((stage, index) => (
                            <StageCard
                              key={stage.name}
                              stage={stage}
                              last={index === funnel.stages.length - 1}
                              seconds={durations.get(stage.name)}
                            />
                          ))}
                        </ol>
                      </section>
                      <CoverageBand funnel={funnel} />
                      <LanesAccordion funnel={funnel} />
                    </>
                  ) : null}
                  {q.key === "boards" && funnel !== null ? (
                    <>
                      <BoardsAccordion funnel={funnel} />
                      <BoardHealth />
                    </>
                  ) : null}
                  {q.key === "judge" && funnel !== null ? (
                    <>
                      <GateBand funnel={funnel} />
                      <JudgeAgreementPanel />
                      <NearMissPanel />
                      <RuleDispositions abstain={funnel.abstain} />
                    </>
                  ) : null}
                  {q.key === "sources" && funnel !== null ? (
                    <>
                      <SourceYield boards={funnel.sources} />
                      <CompanyHiring />
                      <CompanionHistory />
                    </>
                  ) : null}
                  {q.key === "trends" ? (
                    <>
                      <RunTrends />
                      <BuildEconomics />
                      <GapsPanel />
                    </>
                  ) : null}
                  {q.key === "store" ? <StoreHygiene /> : null}
                </div>
              </section>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
