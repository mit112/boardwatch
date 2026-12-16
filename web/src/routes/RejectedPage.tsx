import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import {
  disputeRejection,
  getDetail,
  getRejected,
  markApplied,
  openPdf,
  unapply,
  undisputeRejection,
} from "../api/client";
import type { QueueDetail, RejectedResponse, RejectedRow, Verdict } from "../api/types";
import { ChecksPanel, STATE_TONE, STATE_WORD } from "../components/desk/ChecksPanel";
import type { JobCheck, PanelAction } from "../components/desk/contracts";
import { DeskFrame, Panel } from "../components/desk/DeskFrame";
import type { RailItem } from "../components/desk/JobRail";
import { JobPanel } from "../components/desk/JobPanel";
import { RecordList, type ListItem } from "../components/desk/RecordList";
import { useSettled } from "../hooks/useSettled";
import type { ToastRequest } from "../hooks/useToasts";
import { errorMessage } from "../lib/errorMessage";
import { formatAge, isSafeHttpUrl } from "../lib/format";
import { checksForList, checksOf } from "../lib/jobChecks";

/*
 * FILTERED OUT: the jobs the automatic rules turned away, which the queue only COUNTS in its
 * `ineligible` cell. Read to catch a wrong call, with the employer's own words that caused it, and
 * to act on one: record that you applied anyway (an owner statement outranks a derived verdict), or
 * flag the call as wrong, which records the disagreement for the next precision audit and moves
 * nothing.
 *
 * The page is NOT called "Rejected". That word belongs to an employer's answer to an application
 * you sent, and nothing was sent for any job here. (The route key and the `/api/rejected`
 * endpoint keep their names.)
 *
 * The job text, its marks and the checks are the Jobs screen's own parts.
 */

type ViewId = "all" | "review" | "flagged";

const SETTLE_MS = 120;
const RECORD_ID = "filtered-record";

const EMPTY: Record<ViewId, string> = {
  all: "No delivered job has been filtered out right now. Jobs the rules turn away after a run appear here.",
  review:
    "No second review found a job here free of blockers. One that does puts the job on this list.",
  flagged: "No call is flagged as wrong. Choose “This is wrong” on a job to list it here.",
};

/** The reading that sets a row apart, before the list decides whether it is common enough to drop. */
function factText(row: RejectedRow): string | null {
  if (row.disputed) return "Flagged";
  return row.judge_verdict === "eligible" ? "Review disagrees" : null;
}

/** The requirement that filtered the job: the first one not met, else the first the rules listed. */
function mainCheck(checks: JobCheck[]): JobCheck | null {
  const listed = checksForList(checks);
  return listed.find((check) => check.state === "unmet") ?? listed[0] ?? null;
}

/** The engine's reasons are fragments in lower case. */
function sentence(text: string): string {
  return `${text.charAt(0).toUpperCase()}${text.slice(1)}${/[.!?…]$/.test(text) ? "" : "."}`;
}

/** What the independent review said, in its own words. No review is not agreement. */
const SECOND_REVIEW: Record<Verdict | "none", string> = {
  eligible: "The second review found no blocker.",
  ineligible: "The second review found a blocker too.",
  uncertain: "The second review was unsure.",
  none: "No second review was done.",
};

function Reason({ row, detail }: { row: RejectedRow; detail: QueueDetail | null }) {
  const checks = useMemo(() => (detail === null ? [] : checksOf(detail)), [detail]);
  const main = mainCheck(checks);
  if (detail === null) return <p className="text-sm text-fg-3">…</p>;
  if (main === null) return <p className="text-sm text-fg-2">No reason was recorded for this job.</p>;
  return (
    <>
      <div className="flex flex-col gap-3">
        <div className="grid grid-cols-[24px_1fr_auto] items-start gap-x-3">
          <span
            aria-hidden="true"
            className="grid size-6 place-items-center rounded-sm border border-control text-xs font-semibold text-fg tabular-nums"
          >
            {main.number}
          </span>
          <p className="text-sm font-medium text-fg">{main.headline}</p>
          <span className={`text-sm ${STATE_TONE[main.state]}`}>{STATE_WORD[main.state]}</span>
        </div>
        {main.quote === null ? (
          <p className="text-sm text-fg-3">No quoted text was recorded</p>
        ) : (
          <blockquote className="max-w-[68ch] font-serif text-base leading-relaxed text-fg">
            “{main.quote}”
          </blockquote>
        )}
        <p className="text-sm text-fg-2">
          {sentence(main.detail ?? "The rules read this as a blocker")}
          {` ${SECOND_REVIEW[row.judge_verdict ?? "none"]}`}
        </p>
      </div>
      {main.rule == null && main.field == null ? null : (
        <details className="text-sm text-fg-3">
          <summary className="inline-flex min-h-6 cursor-pointer items-center">Details</summary>
          <dl className="mt-2 flex flex-col gap-1 font-mono text-xs">
            {main.rule == null ? null : <dd>{main.rule}</dd>}
            {main.field == null ? null : <dd>{main.field}</dd>}
          </dl>
        </details>
      )}
    </>
  );
}

export function RejectedPage({ push }: { push: (request: ToastRequest) => void }) {
  const [data, setData] = useState<RejectedResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [chosen, setChosen] = useState<ViewId | null>(null);
  const [pick, setPick] = useState<number | null>(null);
  const [busy, setBusy] = useState<ReadonlySet<number>>(new Set());
  const [activeCheck, setActiveCheck] = useState<number | null>(null);
  const record = useRef<HTMLDivElement>(null);

  const load = useCallback(
    () =>
      getRejected()
        .then((response) => {
          setData(response);
          setError(null);
        })
        .catch((caught: unknown) => {
          setError(caught instanceof Error ? caught.message : "Could not load the filtered-out jobs.");
        }),
    [],
  );

  useEffect(() => {
    void load();
  }, [load]);

  const rowsOf = useMemo<Record<ViewId, RejectedRow[]>>(() => {
    const all = data?.rows ?? [];
    return {
      all,
      review: all.filter((row) => row.judge_verdict === "eligible"),
      flagged: all.filter((row) => row.disputed),
    };
  }, [data]);

  const viewId: ViewId = chosen ?? (rowsOf.review.length > 0 ? "review" : "all");
  const rows = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return rowsOf[viewId].filter(
      (row) =>
        needle === "" ||
        [row.company, row.title, row.location ?? ""].some((field) =>
          field.toLowerCase().includes(needle),
        ),
    );
  }, [rowsOf, viewId, query]);

  /* A job is always selected once there are jobs, and selecting writes nothing. */
  const row = rows.find((entry) => entry.posting_id === pick) ?? rows[0] ?? null;
  const rowId = row?.posting_id ?? null;
  /* Where the selection goes when this job leaves the list: the next one, then the one before. */
  const at = row === null ? -1 : rows.indexOf(row);
  const nextId = (rows[at + 1] ?? rows[at - 1])?.posting_id ?? null;
  const next = useRef({ of: rowId, to: nextId });
  /* The page drew another job. If the one that left took the focus with it, the job now shown gets it. */
  useLayoutEffect(() => {
    const gone = next.current;
    next.current = { of: rowId, to: nextId };
    if (gone.of === null || gone.of === rowId || rows.some((entry) => entry.posting_id === gone.of)) return;
    if (gone.to !== null && gone.to !== rowId && rows.some((entry) => entry.posting_id === gone.to)) {
      setPick(gone.to);
    }
    if (document.activeElement === null || document.activeElement === document.body) {
      document.getElementById(RECORD_ID)?.focus();
    }
  }, [rows, rowId, nextId]);

  /* The job's text, asked for once the selection has rested, and never shown for another job. */
  const settledId = useSettled(rowId, SETTLE_MS);
  const [attempt, setAttempt] = useState(0);
  const [fetched, setFetched] = useState<{ id: number; detail: QueueDetail } | null>(null);
  const [failed, setFailed] = useState<{ id: number; message: string } | null>(null);
  useEffect(() => {
    if (settledId === null) return;
    let live = true;
    void getDetail(settledId)
      .then((detail) => {
        if (live) setFetched({ id: settledId, detail });
      })
      .catch((caught: unknown) => {
        if (live) {
          setFailed({
            id: settledId,
            message: errorMessage(caught, "The text of this job could not be loaded just now."),
          });
        }
      });
    return () => {
      live = false;
    };
  }, [settledId, attempt]);
  const detail = fetched !== null && fetched.id === rowId ? fetched.detail : null;
  const detailError = detail === null && failed !== null && failed.id === rowId ? failed.message : null;
  const retry = useCallback(() => {
    setFailed(null);
    setAttempt((current) => current + 1);
  }, []);

  const main = useMemo(() => (detail === null ? null : mainCheck(checksOf(detail))), [detail]);
  const mainNumber = main?.number ?? null;

  /* The quote that filtered the job is already marked in the text; bring it into view when it is
     below the fold. scrollIntoView moves no focus. */
  useEffect(() => {
    if (mainNumber === null || main?.span == null) return;
    const mark = record.current?.querySelector<HTMLElement>(`[data-marks~="${String(mainNumber)}"]`);
    const box = mark?.closest<HTMLElement>(".overflow-auto");
    if (mark == null || box == null) return;
    const at = mark.getBoundingClientRect();
    const frame = box.getBoundingClientRect();
    if (at.bottom > frame.bottom || at.top < frame.top) mark.scrollIntoView?.({ block: "center" });
  }, [detail, main, mainNumber]);

  const mark = useCallback((postingId: number, on: boolean) => {
    setBusy((current) => {
      const next = new Set(current);
      if (on) next.add(postingId);
      else next.delete(postingId);
      return next;
    });
  }, []);

  const fail = useCallback(
    (caught: unknown, fallback: string) => {
      push({ message: errorMessage(caught, fallback), tone: "error" });
    },
    [push],
  );

  /* Dispute and its withdrawal, each a real write with the other as its undo. The refetch settles
     the row AND the count. */
  const onDispute = useCallback(
    (target: RejectedRow) => {
      const named = `${target.company} — ${target.title}`;
      const disputing = !target.disputed;
      const write = disputing ? disputeRejection : undisputeRejection;
      const inverse = disputing ? undisputeRejection : disputeRejection;
      mark(target.posting_id, true);
      void write(target.posting_id)
        .then(() => {
          push({
            message: disputing
              ? `Flagged the call on ${named} as wrong. It stays filtered out; the flag is kept for the next audit.`
              : `Withdrew the flag on ${named}.`,
            undo: () => {
              void inverse(target.posting_id)
                .then(() => load())
                .catch((caught: unknown) => {
                  fail(caught, "Could not undo that.");
                });
            },
          });
          return load();
        })
        .catch((caught: unknown) => {
          fail(caught, "Could not record that.");
        })
        .finally(() => {
          mark(target.posting_id, false);
        });
    },
    [fail, load, mark, push],
  );

  /* Apply anyway: the queue's own mark, whose undo is the queue's own withdrawal. */
  const onApplied = useCallback(
    (target: RejectedRow) => {
      mark(target.posting_id, true);
      void markApplied(target.posting_id)
        .then(() => {
          push({
            message: `Application recorded for ${target.company} — ${target.title}. Undo withdraws it.`,
            undo: () => {
              void unapply(target.posting_id)
                .then(() => load())
                .catch((caught: unknown) => {
                  fail(caught, "Could not withdraw that application.");
                });
            },
          });
          return load();
        })
        .catch((caught: unknown) => {
          fail(caught, "Could not record that application.");
        })
        .finally(() => {
          mark(target.posting_id, false);
        });
    },
    [fail, load, mark, push],
  );

  const factOf = useMemo(() => {
    const counts = new Map<string, number>();
    for (const entry of rows) {
      const text = factText(entry);
      if (text !== null) counts.set(text, (counts.get(text) ?? 0) + 1);
    }
    /* A reading true of a third of the list or more tells the reader nothing about one job. */
    return (entry: RejectedRow): string | null => {
      const text = factText(entry);
      return text !== null && (counts.get(text) ?? 0) * 3 < rows.length ? text : null;
    };
  }, [rows]);

  const itemOf = useCallback(
    (entry: RejectedRow): ListItem => {
      const fact = factOf(entry);
      return {
        id: entry.posting_id,
        title: entry.title,
        meta: entry.location == null || entry.location === "" ? entry.company : `${entry.company} · ${entry.location}`,
        when: formatAge(entry.posted_days),
        fact: fact === null ? null : { text: fact, tone: "plain" },
      };
    },
    [factOf],
  );

  const onSelectRow = useCallback((entry: RejectedRow) => {
    setPick(entry.posting_id);
  }, []);
  const focusRecord = useCallback(() => {
    document.getElementById(RECORD_ID)?.focus();
  }, []);

  if (error !== null) {
    return (
      <div role="alert" className="m-6 flex max-w-xl flex-col items-start gap-3 rounded-md border border-frame bg-surface p-6">
        <h1 className="text-lg text-fg">The filtered-out jobs could not be loaded.</h1>
        <p className="text-sm text-fg-2">{error}</p>
        <button
          type="button"
          onClick={() => {
            setError(null);
            void load();
          }}
          className="inline-flex h-8 items-center rounded-sm bg-primary px-4 text-sm font-semibold text-on-primary hover:bg-primary-strong"
        >
          Try again
        </button>
      </div>
    );
  }
  if (data === null) {
    return (
      <p role="status" className="p-6 text-sm text-fg-2">
        Loading the filtered-out jobs…
      </p>
    );
  }

  const items: RailItem<ViewId>[] = [
    { id: "all", label: "All", group: "Filtered out", count: rowsOf.all.length },
    { id: "review", label: "Review disagrees", group: "Filtered out", count: rowsOf.review.length },
    { id: "flagged", label: "Flagged as wrong", group: "Filtered out", count: rowsOf.flagged.length },
  ];
  const label = items.find((item) => item.id === viewId)?.label ?? "All";
  const select = (id: ViewId) => {
    setChosen(id);
    setPick(null);
  };

  const inFlight = row !== null && busy.has(row.posting_id);
  const url = row?.apply_url ?? null;
  const actions: PanelAction[] =
    row === null
      ? []
      : [
          {
            label: row.disputed ? "Withdraw flag" : "This is wrong",
            title: row.disputed
              ? "Withdraw your flag on this call."
              : "Record that you think this call is wrong. The job stays filtered out.",
            primary: true,
            busy: inFlight,
            onSelect: () => {
              onDispute(row);
            },
          },
          ...(isSafeHttpUrl(url) && url !== null ? [{ label: "Open job page", href: url }] : []),
          {
            label: "Record application anyway",
            title: "You applied despite the filter. Moves it to the Applied page; undoable from the toast.",
            busy: inFlight,
            onSelect: () => {
              onApplied(row);
            },
          },
          ...(row.pdf_available
            ? [
                {
                  label: "Preview résumé",
                  onSelect: () => {
                    void openPdf(row.posting_id).catch((caught: unknown) => {
                      fail(caught, "Could not open the PDF.");
                    });
                  },
                },
              ]
            : []),
        ];

  return (
    <DeskFrame
      title="Filtered out"
      railLabel="Filtered-out lists"
      items={items}
      current={viewId}
      onSelect={select}
      list={
        <RecordList
          key={viewId}
          label={label}
          rows={rows}
          itemOf={itemOf}
          selectedId={rowId}
          onSelect={onSelectRow}
          onEnter={focusRecord}
          toolbar={
            <input
              type="search"
              aria-label="Search company, title or place"
              placeholder="Search jobs"
              value={query}
              onChange={(event) => {
                setQuery(event.target.value);
              }}
              className="h-8 min-w-0 flex-1 rounded-sm border border-control bg-surface px-3 text-sm text-fg placeholder:text-fg-3 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg"
            />
          }
          empty={
            query.trim() !== ""
              ? "No filtered-out job matches that search. Clear the search to see them again."
              : EMPTY[viewId]
          }
        />
      }
      record={
        row === null ? (
          <p className="self-start p-6 text-sm text-fg-2">No job to show.</p>
        ) : (
          <div
            id={RECORD_ID}
            ref={record}
            tabIndex={-1}
            onKeyDown={(event) => {
              if (event.key !== "Escape" || event.metaKey || event.ctrlKey || event.altKey) return;
              document.querySelector<HTMLElement>(`[data-row-id="${String(row.posting_id)}"]`)?.focus();
            }}
            className="min-h-0 flex-1 rounded-md focus:outline-none focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg"
          >
            <JobPanel
              key={row.posting_id}
              row={row}
              detail={detail}
              error={detailError}
              onRetry={retry}
              banner={null}
              recording={false}
              onAct={() => undefined}
              more={[]}
              actions={actions}
              readings={false}
              noText="No text was saved for this job."
              activeCheck={activeCheck ?? mainNumber}
              onActiveCheck={setActiveCheck}
            />
          </div>
        )
      }
      side={
        row === null ? null : (
          <>
            <Panel title="Why it was filtered out">
              <Reason row={row} detail={detail} />
            </Panel>
            {detail !== null && main !== null && checksOf(detail).length > 1 ? (
              <ChecksPanel
                key={row.posting_id}
                row={row}
                title="Other checks"
                except={main.number}
                detail={detail}
                activeCheck={activeCheck}
                onActiveCheck={setActiveCheck}
                onShowMark={(index) => {
                  setActiveCheck(index);
                  record.current
                    ?.querySelector(`[data-marks~="${String(index)}"]`)
                    ?.scrollIntoView?.({ block: "center" });
                }}
              />
            ) : null}
          </>
        )
      }
    />
  );
}
