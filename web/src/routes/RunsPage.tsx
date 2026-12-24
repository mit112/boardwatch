import type { ReactNode } from "react";
import { useCallback, useEffect, useRef, useState } from "react";

import { getFunnel, getRuns } from "../api/client";
import type { RunFunnel, RunSummary } from "../api/types";
import { BoardHealth } from "../components/BoardHealth";
import { BuildEconomics } from "../components/BuildEconomics";
import { CompanionHistory } from "../components/CompanionHistory";
import { CompanyHiring } from "../components/CompanyHiring";
import { DeskFrame } from "../components/desk/DeskFrame";
import { RecordList } from "../components/desk/RecordList";
import { GapsPanel } from "../components/GapsPanel";
import { JudgeAgreementPanel } from "../components/JudgeAgreementPanel";
import { NearMissPanel } from "../components/NearMissPanel";
import { RuleDispositions } from "../components/RuleDispositions";
import { RunProgress } from "../components/RunProgress";
import {
  BoardsPanel,
  CoveragePanel,
  LanesPanel,
  ReviewPanel,
  RunSummaryPanel,
  StepsPanel,
} from "../components/RunPanels";
import { RunTrends } from "../components/RunTrends";
import { SourceYield } from "../components/SourceYield";
import { StoreHygiene } from "../components/StoreHygiene";
import { useSettled } from "../hooks/useSettled";
import { runRow } from "../lib/runRow";
import { keepsDetails, newestNight, nightKind, runVerdict, usualFailed, type FunnelView, type TodoTarget, type VerdictKind } from "../lib/runVerdict";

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
      <h2 className="text-sm font-semibold text-fg">{title}</h2>
      <p className="mt-1 text-sm text-fg-2">{body}</p>
      {actions.length === 0 ? null : (
        <div className="mt-4 flex flex-wrap gap-2">
          {actions.map((action, index) => (
            <button
              key={action.label}
              type="button"
              onClick={action.onClick}
              className={`h-8 rounded-sm px-3 text-sm ${
                index === 0
                  ? "bg-primary text-on-primary hover:bg-primary-strong"
                  : "border border-control text-fg hover:bg-surface-3"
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
 * would otherwise throw inside the render. `null` is allowed where the type allows it.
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
/** Choosing a run asks the server for its details, so holding `j` must not ask for every one passed. */
const SETTLE_MS = 120;
/** A run with no more notes than this shows them without being asked. */
const NOTES_AT_REST = 5;

type FunnelState =
  | { kind: "loading" }
  | { kind: "ready"; funnel: RunFunnel }
  /** The run is listed but no details are stored for it. NOT a failure of the request. */
  | { kind: "absent" }
  /** A file came back but lacks parts the page reads (an older writer, or a cut-off file). */
  | { kind: "unusable" }
  | { kind: "failed" };

type ViewId = "overview" | "steps" | "boards" | "review" | "sources" | "trends" | "store";

const VIEWS: { id: ViewId; label: string; group: string; needsFunnel: boolean }[] = [
  { id: "overview", label: "Overview", group: "This run", needsFunnel: false },
  { id: "steps", label: "Steps", group: "This run", needsFunnel: true },
  { id: "boards", label: "Boards", group: "This run", needsFunnel: true },
  { id: "review", label: "Review", group: "This run", needsFunnel: true },
  { id: "sources", label: "Sources", group: "Across runs", needsFunnel: true },
  { id: "trends", label: "Trends", group: "Across runs", needsFunnel: false },
  { id: "store", label: "Store", group: "Across runs", needsFunnel: false },
];

const TARGET_VIEW: Record<TodoTarget, ViewId> = { boards: "boards", judge: "review", path: "steps" };

const LINK =
  "inline-flex min-h-8 items-center rounded-sm text-left text-sm text-fg underline underline-offset-4 hover:text-fg-2 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg";

export function RunsPage() {
  const [runs, setRuns] = useState<RunSummary[] | null>(null);
  const [runsFailed, setRunsFailed] = useState(false);
  const [runId, setRunId] = useState<number | null>(null);
  /* What was read, and for which run: an answer for another run is never shown as this one's. */
  const [result, setResult] = useState<{ id: number; state: FunnelState } | null>(null);
  /*
   * Set while the PAGE is choosing the run (the opening load) and cleared the moment the reader
   * picks one. A run with no stored funnel (a résumé re-render writes a run row and no funnel)
   * hands over to the next older one instead of opening on an error.
   */
  const [choosing, setChoosing] = useState(true);
  /* The run the page skipped past, so the reader is told what was left out. */
  const [skipped, setSkipped] = useState<number | null>(null);
  const [attempt, setAttempt] = useState(0);
  /* Reads this run's details again. `attempt` reads the list again, which starts over at the newest. */
  const [detailAttempt, setDetailAttempt] = useState(0);
  const [view, setView] = useState<ViewId>("overview");
  const record = useRef<HTMLDivElement>(null);
  const focusRecord = useRef(false);

  // The page's own walk is not debounced; a reader moving down the list is.
  const settledId = useSettled(runId, SETTLE_MS);
  const fetchId = choosing ? runId : settledId;

  useEffect(() => {
    let live = true;
    void getRuns()
      .then((response) => {
        if (!live) return;
        setRuns(response.runs);
        setRunId(newestNight(response.runs)?.id ?? null);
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
    if (fetchId === null) return;
    let live = true;
    const done = (state: FunnelState) => {
      setResult({ id: fetchId, state });
    };
    /* This run has no funnel the page can draw. While the page is still choosing the run, hand
       over to the next older one; otherwise say which. */
    const passOver = (kind: "absent" | "unusable") => {
      const list = runs ?? [];
      const index = list.findIndex((run) => run.id === fetchId);
      const next = list[index + 1];
      if (choosing && next !== undefined && index + 1 < FALLBACK_LOOKBACK) {
        setSkipped((current) => current ?? fetchId);
        setRunId(next.id);
        return;
      }
      done({ kind });
    };
    void getFunnel(fetchId)
      .then((funnel) => {
        if (!live) return;
        if (isDrawable(funnel)) done({ kind: "ready", funnel });
        else passOver("unusable");
      })
      .catch((caught: unknown) => {
        if (!live) return;
        if (!isNotFound(caught)) {
          done({ kind: "failed" });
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
  }, [fetchId, attempt, detailAttempt]);

  useEffect(() => {
    if (focusRecord.current) {
      focusRecord.current = false;
      record.current?.focus();
    }
  }, [view]);

  const state: FunnelState =
    result !== null && result.id === runId ? result.state : { kind: "loading" };
  const funnel = state.kind === "ready" ? state.funnel : null;
  const selected = runs?.find((run) => run.id === runId) ?? null;
  const funnelView: FunnelView = funnel !== null ? funnel : state.kind === "ready" ? "loading" : state.kind;
  const verdict =
    selected === null
      ? null
      : runVerdict({
          run: selected,
          funnel: funnelView,
          newest: newestNight(runs ?? [])?.id === selected.id,
          usual: usualFailed(selected, runs ?? []),
          now: new Date(),
        });

  /* A view that needs the stored funnel is left out while this run has none, and the page shows
     Overview; the choice is kept, so a run that has it brings the view back. */
  const available = VIEWS.filter((entry) => !entry.needsFunnel || funnel !== null);
  const current: ViewId = available.some((entry) => entry.id === view) ? view : "overview";

  const retry = () => {
    setResult(null);
    setDetailAttempt((value) => value + 1);
  };
  const showNewestWithFunnel = () => {
    setChoosing(true);
    setSkipped(null);
    setResult(null);
    setRunId(newestNight(runs ?? [])?.id ?? null);
    setAttempt((value) => value + 1);
  };
  const selectRun = useCallback((run: RunSummary) => {
    setChoosing(false);
    setSkipped(null);
    setRunId(run.id);
  }, []);
  const openTarget = (target: TodoTarget) => {
    focusRecord.current = true;
    setView(TARGET_VIEW[target]);
  };
  const toRow = () => {
    document.querySelector<HTMLElement>(`[data-row-id="${String(runId)}"]`)?.focus();
  };

  /* The list says what each night's summary alone can say, except for the run that is open: its
     row follows the verdict, so the two cannot disagree. */
  const kindOf = (run: RunSummary): VerdictKind =>
    verdict !== null && run.id === runId && funnelView !== "loading" ? verdict.kind : nightKind(run, usualFailed(run, runs ?? []));

  const list = (
    <RecordList<RunSummary>
      label="Runs"
      rows={runs ?? []}
      itemOf={(run) => runRow(run, kindOf(run))}
      selectedId={runId}
      onSelect={selectRun}
      onEnter={() => {
        record.current?.focus();
      }}
      toolbar={
        <span className="text-sm font-semibold text-fg">
          {runs === null ? "Runs" : `Last ${runs.length.toLocaleString()} runs`}
        </span>
      }
      empty={runsFailed ? "No runs to show." : runs === null ? "Loading runs…" : "No runs are recorded yet."}
    />
  );

  const overview: ReactNode =
    runsFailed ? (
      <RunsNotice
        title="The run list could not be loaded."
        body="Your jobs are unaffected. This is the pipeline's own history, and it only reads from the store."
        actions={[
          {
            label: "Try again",
            onClick: () => {
              setRunsFailed(false);
              setAttempt((value) => value + 1);
            },
          },
        ]}
      />
    ) : verdict === null ? null : (
      <>
        <section
          aria-label="Verdict"
          className="flex flex-col gap-4 rounded-md border border-frame bg-surface p-6"
        >
          <div className="flex flex-col gap-1">
            <h2 className="text-lg font-semibold text-fg">
              {funnelView === "loading" ? "Reading this run…" : verdict.label}
            </h2>
            <p className="max-w-[75ch] text-sm text-fg-2">
              {funnelView === "loading" ? `Run ${String(selected?.id ?? "")}` : verdict.detail}
            </p>
            {skipped === null ? null : (
              <p role="status" className="text-sm text-fg-3">
                Showing run {runId}, the newest with details. Run {skipped} has none.
              </p>
            )}
          </div>
          {funnel !== null && funnel.fatal != null ? (
            /* The reason, verbatim and selectable: it names the unaccounted job ids, the only part
               of a fatal a reader can act on. Mono: an artifact string, not prose. */
            <p className="font-display text-sm break-words text-fg">{funnel.fatal}</p>
          ) : null}
          {funnel === null || funnel.errors.length === 0 ? null : (
            /* Few are read at once; a nightly's hundred and more wait until they are asked for. */
            <details open={funnel.errors.length <= NOTES_AT_REST} key={funnel.run_id} className="group text-sm text-fg-2">
              <summary className="flex min-h-8 w-fit cursor-pointer items-center gap-2 rounded-sm hover:text-fg">
                <span aria-hidden="true" className="text-fg-3 group-open:rotate-90">
                  ›
                </span>
                {`${funnel.errors.length.toLocaleString()} ${funnel.errors.length === 1 ? "note" : "notes"} from the run`}
              </summary>
              <ul className="flex flex-col gap-1 pt-2">
                {funnel.errors.map((message, index) => (
                  // Keyed on position AND text: two identical notes are two notes.
                  <li key={`${String(index)}:${message}`} className="break-words">
                    {message}
                  </li>
                ))}
              </ul>
            </details>
          )}
          {funnelView === "loading" ? null : (
            <div className="flex flex-col gap-1 border-t border-divider pt-4">
              <h3 className="text-xs text-fg-3">What to do</h3>
              {verdict.todo.length === 0 ? (
                <p className="text-sm text-fg-2">Nothing to do.</p>
              ) : (
                <ul className="flex flex-col">
                  {verdict.todo.map((item) => (
                    <li key={item.text}>
                      {item.target === null ? (
                        <span className="inline-flex min-h-8 items-center text-sm text-fg-2">{item.text}</span>
                      ) : (
                        <button
                          type="button"
                          onClick={() => {
                            openTarget(item.target as TodoTarget);
                          }}
                          className={LINK}
                        >
                          {item.text}
                        </button>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </section>
        {state.kind === "absent" && selected !== null && !keepsDetails(selected) ? null : state.kind === "absent" ? (
          <RunsNotice
            title={`No details are stored for run ${String(runId)}.`}
            body="The run is listed, but its breakdown is not on disk, so it cannot be shown. Nothing about your jobs depends on it."
            actions={[
              { label: "Show the newest run that has details", onClick: showNewestWithFunnel },
              { label: "Try again", onClick: retry },
            ]}
          />
        ) : state.kind === "unusable" ? (
          <RunsNotice
            title={`The details for run ${String(runId)} can't be drawn.`}
            body="Its file is missing parts this page needs. It may have been written by an older version, or cut off. Nothing about your jobs depends on it."
            actions={[
              { label: "Show the newest run that has details", onClick: showNewestWithFunnel },
              { label: "Try again", onClick: retry },
            ]}
          />
        ) : state.kind === "failed" ? (
          <RunsNotice
            title="This run's details could not be loaded just now."
            body="The run list is still current. The store may be busy; trying again usually works."
            actions={[{ label: "Try again", onClick: retry }]}
          />
        ) : null}
        {selected === null ? null : <RunSummaryPanel run={selected} />}
      </>
    );

  let middle: ReactNode = overview;
  let side: ReactNode = null;
  if (current === "overview") {
    side = (
      <>
        <RunProgress />
        {funnel === null ? null : (
          <>
            <ReviewPanel funnel={funnel} />
            <CoveragePanel funnel={funnel} />
          </>
        )}
      </>
    );
  } else if (funnel !== null) {
    if (current === "steps") {
      middle = <StepsPanel funnel={funnel} />;
      side = (
        <>
          {selected === null ? null : <RunSummaryPanel run={selected} />}
          <LanesPanel funnel={funnel} />
        </>
      );
    } else if (current === "boards") {
      middle = <BoardsPanel funnel={funnel} />;
      side = <BoardHealth />;
    } else if (current === "review") {
      middle = (
        <>
          <ReviewPanel funnel={funnel} />
          <JudgeAgreementPanel />
        </>
      );
      side = (
        <>
          <RuleDispositions abstain={funnel.abstain} />
          <NearMissPanel />
        </>
      );
    } else if (current === "sources") {
      middle = (
        <>
          <SourceYield boards={funnel.sources} />
          <CompanyHiring />
        </>
      );
      side = <CompanionHistory />;
    }
  }

  const whole: ReactNode | undefined =
    current === "trends" ? (
      <div className="flex flex-col gap-4 min-[2100px]:gap-6">
        <RunTrends />
        <div className="grid items-start gap-4 min-[1400px]:grid-cols-2 min-[2100px]:gap-6">
          <BuildEconomics />
          <GapsPanel />
        </div>
      </div>
    ) : current === "store" ? (
      <StoreHygiene />
    ) : undefined;

  return (
    <DeskFrame<ViewId>
      title="Runs"
      railLabel="Run views"
      items={available.map(({ id, label, group }) => ({ id, label, group, count: null }))}
      current={current}
      onSelect={setView}
      list={list}
      record={
        <div
          ref={record}
          role="region"
          aria-label="Selected run"
          tabIndex={-1}
          onKeyDown={(event) => {
            const target = event.target as HTMLElement;
            if (event.key !== "Escape" || ["INPUT", "SELECT", "TEXTAREA"].includes(target.tagName)) return;
            event.preventDefault();
            toRow();
          }}
          className="flex min-h-0 flex-1 flex-col gap-4 overflow-auto focus:outline-none min-[2100px]:gap-6"
        >
          {middle}
        </div>
      }
      side={side}
      {...(whole === undefined ? {} : { whole })}
    />
  );
}
