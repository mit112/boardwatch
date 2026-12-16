import { applicationSite } from "../lib/applicationSite";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  disputeRejection,
  getDetail,
  getRejected,
  markApplied,
  openPdf,
  unapply,
  undisputeRejection,
} from "../api/client";
import type { QueueDetail, RejectedResponse, RejectedRow, RequirementView } from "../api/types";
import { Badge } from "../components/Badge";
import { Icon } from "../components/Icon";
import type { ToastRequest } from "../hooks/useToasts";
import { EM_DASH, isSafeHttpUrl } from "../lib/format";
import { requirementState } from "../lib/jobStatus";

/*
 * FILTERED OUT: the jobs the automatic rules turned away, which the queue only COUNTS in its
 * `ineligible` cell. Read to catch a wrong call — each job's evidence names the rule and quotes
 * the span it read — and to act on one: record that you applied anyway (an owner statement
 * outranks a derived verdict), or flag the call as wrong, which records the disagreement for the
 * next precision audit and moves nothing.
 *
 * The page is NOT called "Rejected". That word belongs to an employer's answer to an application
 * you sent, and nothing was sent for any job here: these are our rules' calls, and they can be
 * wrong. (The route key and the `/api/rejected` endpoint keep their names.)
 *
 * Jobs the independent review found no blocker in arrive first and can be shown alone: the rules
 * and the review disagreeing is the likeliest sign of a wrong call.
 */

const BUTTON =
  "inline-flex min-h-11 items-center rounded-sm px-3 text-sm font-medium text-fg-2 transition-colors duration-150 ease-in-out hover:bg-surface-3 hover:text-fg disabled:text-fg-3";

/** Evidence rows the rules recorded — the ones carrying a `rule` — with what failed first. A row
 *  without a rule is a résumé-coverage term, which is not about the rejection. */
const ORDER: Record<string, number> = { unmet: 0, unconfirmed: 1, not_assessed: 2, satisfied: 3 };

function evidenceRows(requirements: RequirementView[]): RequirementView[] {
  return requirements
    .filter((item) => item.rule !== null)
    .sort((a, b) => (ORDER[requirementState(a)] ?? 4) - (ORDER[requirementState(b)] ?? 4));
}

function Evidence({ postingId, named }: { postingId: number; named: string }) {
  const [detail, setDetail] = useState<QueueDetail | null>(null);
  const [failed, setFailed] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    void getDetail(postingId)
      .then((response) => {
        if (live) setDetail(response);
      })
      .catch((caught: unknown) => {
        if (live) {
          setFailed(
            caught instanceof Error
              ? "The evidence for this job could not be loaded just now. Closing and opening it again usually works."
              : "Could not load the evidence.",
          );
        }
      });
    return () => {
      live = false;
    };
  }, [postingId]);

  if (failed !== null) {
    return (
      <p role="alert" className="text-sm text-fg">
        {failed}
      </p>
    );
  }
  if (detail === null) {
    return (
      <p role="status" className="text-sm text-fg-2">
        Loading the evidence…
      </p>
    );
  }
  const rows = evidenceRows(detail.requirements);
  return (
    <div className="flex flex-col gap-6">
      {rows.length === 0 ? (
        <p className="text-sm text-fg-2">No eligibility rule recorded evidence for this posting.</p>
      ) : (
        <ul aria-label={`Why ${named} was filtered out`} className="flex flex-col gap-6">
          {rows.map((item) => (
            <li key={`${item.rule ?? ""}-${item.requirement}`} className="flex flex-col gap-2">
              {item.quote === null ? (
                <p className="text-sm text-fg-3">No quoted text was recorded for this reason.</p>
              ) : (
                /* The employer's own words, so the serif voice, at the size of job text. */
                <blockquote className="max-w-[68ch] font-serif text-base leading-[1.65] text-fg">
                  “{item.quote}”
                </blockquote>
              )}
              <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm text-fg-2">
                {/* In words: "not met" is the reading that filters, and it must not be told apart
                    from "not confirmed" by colour alone. */}
                {requirementState(item) === "unmet" ? (
                  <Badge label="not met" emphasis="strong" />
                ) : (
                  <span>
                    {requirementState(item) === "satisfied"
                      ? "met"
                      : requirementState(item) === "unconfirmed"
                        ? "not confirmed"
                        : EM_DASH}
                  </span>
                )}
                <span className="font-mono text-xs text-fg-3">{item.rule}</span>
                {item.profile_field === null ? null : (
                  <span className="text-fg-3">
                    read <span className="font-mono text-xs">{item.profile_field}</span>
                  </span>
                )}
              </p>
              {item.rationale === null ? null : (
                <p className="max-w-[75ch] text-sm text-fg-2">{item.rationale}</p>
              )}
            </li>
          ))}
        </ul>
      )}
      {detail.jd_body === null ? null : (
        <details className="text-sm text-fg-2">
          <summary className="inline-flex min-h-11 cursor-pointer items-center">
            The job description
          </summary>
          {/* Third-party text, rendered as text and never as markup. */}
          <p className="mt-2 max-w-[68ch] font-serif text-base leading-[1.7] whitespace-pre-wrap">
            {detail.jd_body}
          </p>
        </details>
      )}
    </div>
  );
}

export function RejectedPage({ push }: { push: (request: ToastRequest) => void }) {
  const [data, setData] = useState<RejectedResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [gateOnly, setGateOnly] = useState(false);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  /* Set by a pick, so focus follows the reader into the record and not on a mere refetch. */
  const focusRecord = useRef(false);
  const [busy, setBusy] = useState<ReadonlySet<number>>(new Set());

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

  useEffect(() => {
    if (focusRecord.current && selectedId !== null) {
      heading.current?.focus();
      focusRecord.current = false;
    }
  }, [selectedId]);

  const mark = useCallback((postingId: number, on: boolean) => {
    setBusy((current) => {
      const next = new Set(current);
      if (on) next.add(postingId);
      else next.delete(postingId);
      return next;
    });
  }, []);

  /* Dispute and its withdrawal, each a real write; the refetch settles the row AND the count. */
  const onDispute = useCallback(
    (row: RejectedRow) => {
      const named = `${row.company} — ${row.title}`;
      const write = row.disputed ? undisputeRejection : disputeRejection;
      mark(row.posting_id, true);
      void write(row.posting_id)
        .then(() => {
          push({
            message: row.disputed
              ? `Withdrew the flag on ${named}.`
              : `Flagged the call on ${named} as wrong. It stays filtered out; the flag is kept for the next audit.`,
          });
          return load();
        })
        .catch((caught: unknown) => {
          push({
            message: caught instanceof Error ? caught.message : "Could not record that.",
            tone: "error",
          });
        })
        .finally(() => {
          mark(row.posting_id, false);
        });
    },
    [load, mark, push],
  );

  /* Apply anyway: the queue's own mark, whose undo is the queue's own withdrawal. */
  const onApplied = useCallback(
    (row: RejectedRow) => {
      mark(row.posting_id, true);
      void markApplied(row.posting_id)
        .then(() => {
          push({
            message: `Application recorded for ${row.company} — ${row.title}. Undo withdraws it.`,
            undo: () => {
              void unapply(row.posting_id)
                .then(() => load())
                .catch((caught: unknown) => {
                  push({
                    message:
                      caught instanceof Error ? caught.message : "Could not withdraw that application.",
                    tone: "error",
                  });
                });
            },
          });
          return load();
        })
        .catch((caught: unknown) => {
          push({
            message: caught instanceof Error ? caught.message : "Could not record that application.",
            tone: "error",
          });
        })
        .finally(() => {
          mark(row.posting_id, false);
        });
    },
    [load, mark, push],
  );

  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return (data?.rows ?? []).filter(
      (row) =>
        (!gateOnly || row.judge_verdict === "eligible") &&
        (needle === "" ||
          [row.company, row.title, row.location ?? ""].some((field) =>
            field.toLowerCase().includes(needle),
          )),
    );
  }, [data, query, gateOnly]);

  if (error !== null) {
    return (
      <div role="alert" className="max-w-2xl rounded-md bg-surface-2 p-5">
        <h2 className="text-base text-fg">The filtered-out jobs could not be loaded.</h2>
        <p className="mt-1 text-sm text-fg-2">
          Your jobs are unaffected. Trying again usually works.
        </p>
        <p className="mt-2 text-xs text-fg-3">{error}</p>
        <button
          type="button"
          onClick={() => {
            setError(null);
            void load();
          }}
          className="mt-4 inline-flex min-h-11 items-center gap-2 rounded-sm bg-primary px-4 text-sm font-semibold text-on-primary transition-colors duration-150 ease-in-out hover:bg-primary-strong"
        >
          <Icon name="refresh" />
          Try again
        </button>
      </div>
    );
  }
  if (data === null) {
    return (
      <div aria-busy="true" className="flex flex-col gap-3">
        <p role="status" className="text-sm text-fg-2">
          Loading the filtered-out jobs…
        </p>
        <span className="skeleton h-16 w-full max-w-xl" />
        <span className="skeleton h-64 w-full" />
      </div>
    );
  }

  const selected = data.rows.find((row) => row.posting_id === selectedId) ?? null;
  const selectedName = selected === null ? "" : `${selected.company} — ${selected.title}`;
  const inFlight = selected !== null && busy.has(selected.posting_id);
  const url = selected?.apply_url ?? null;
  const BUTTON_LINE =
    "inline-flex min-h-11 items-center rounded-sm border border-control px-3 text-sm text-fg-2 transition-colors duration-150 ease-in-out hover:border-fg-2 hover:text-fg disabled:text-fg-3";

  return (
    <div className="flex flex-col gap-6">
      <h1 className="page-title">Filtered out</h1>

      <div className="grid items-start gap-6 min-[1400px]:grid-cols-[minmax(0,56rem)_minmax(0,1fr)]">
        <div className="flex min-w-0 flex-col gap-6">
          <section
            aria-label="Filtered-out jobs status"
            className="flex flex-wrap items-center gap-x-4 gap-y-3 rounded-md border border-frame bg-surface p-6"
          >
            <input
              type="search"
              aria-label="Search company, title or place"
              value={query}
              onChange={(event) => {
                setQuery(event.target.value);
              }}
              placeholder="Search company, title or place"
              className="min-h-11 w-full rounded-sm border border-control bg-surface px-3 text-sm text-fg placeholder:text-fg-3 transition-colors duration-150 ease-in-out hover:border-fg-2 focus:border-fg-2"
            />
            {data.counts.gate_eligible === 0 && !gateOnly ? null : (
            <button
              type="button"
              aria-pressed={gateOnly}
              aria-label={`independent review found no blocker ${data.counts.gate_eligible.toLocaleString()} — ${
                gateOnly ? "showing only these, activate to clear" : "show only these"
              }`}
              title="Filtered out by the rules, but the independent review read the posting and found no blocker. Click to show only these."
              onClick={() => {
                setGateOnly((current) => !current);
              }}
              className={`inline-flex min-h-9 items-center gap-2 rounded-sm border px-3 text-sm transition-colors duration-[120ms] ease-snap ${
                gateOnly
                  ? "border-fg bg-surface-3 font-semibold text-fg"
                  : "border-control text-fg-2 hover:bg-surface-2"
              }`}
            >
              <span aria-hidden="true">Review found no blocker</span>
              <span aria-hidden="true" className="tabular-nums">
                {data.counts.gate_eligible.toLocaleString()}
              </span>
            </button>
            )}
            <div role="status" className="ml-auto text-sm text-fg-2 tabular-nums">
              Showing {visible.length.toLocaleString()} of {data.counts.total.toLocaleString()}
              {data.counts.disputed > 0
                ? ` · ${data.counts.disputed.toLocaleString()} flagged as wrong`
                : ""}
            </div>
          </section>

          <section
            aria-label="Filtered-out job list"
            className="rounded-md border border-frame bg-surface py-3"
          >
            {visible.length > 0 ? (
              <ul>
                {visible.map((row) => {
                  const current = row.posting_id === selectedId;
                  return (
                    <li key={row.posting_id}>
                      <button
                        type="button"
                        aria-current={current ? "true" : undefined}
                        onClick={() => {
                          focusRecord.current = true;
                          setSelectedId(row.posting_id);
                        }}
                        className={`grid min-h-16 w-full grid-cols-[minmax(0,1fr)_auto] items-center gap-x-4 gap-y-1 border-l-4 px-6 py-3 text-left transition-colors duration-[120ms] ease-snap hover:bg-surface-2 ${
                          current ? "border-fg bg-surface-3" : "border-transparent"
                        }`}
                      >
                        <span className="truncate text-base font-semibold text-fg">
                          {row.title}
                        </span>
                        <span className="flex items-center justify-end gap-2 empty:hidden">
                          {/* Only what sets a row apart: the review reading differently from the
                              rules, and the reader's own flag. */}
                          {row.judge_verdict === "eligible" ? (
                            <Badge
                              label="Review found no blocker"
                              emphasis="strong"
                              reason="Filtered out by the rules, but the independent review read the posting and found no blocker."
                            />
                          ) : null}
                          {row.disputed ? (
                            <Badge
                              label="flagged as wrong"
                              reason="You flagged this call as wrong. It stands until the rules change."
                            />
                          ) : null}
                        </span>
                        <span className="col-span-2 truncate text-sm text-fg-2">
                          <span>{row.company}</span>
                          {row.location === null ? "" : ` · ${row.location}`}
                        </span>
                      </button>
                    </li>
                  );
                })}
              </ul>
            ) : (
              <p className="px-6 py-10 text-center text-sm text-fg-2">
                {data.rows.length === 0
                  ? "No delivered job has been filtered out right now."
                  : query.trim() !== ""
                    ? "No filtered-out job matches that search. Clear the search to see them all."
                    : "None of these was read as clear by the independent review. Turn off the independent review filter to see them all."}
              </p>
            )}
          </section>
        </div>

        {selected === null ? (
          <p className="rounded-md border border-frame bg-surface p-6 text-sm text-fg-3">
            Pick a job to see why it was filtered out.
          </p>
        ) : (
          <section
            aria-label="Why this job was filtered out"
            className="flex min-w-0 flex-col gap-6 rounded-md border border-frame bg-surface p-6"
          >
            <div>
              <h2
                ref={heading}
                tabIndex={-1}
                className="text-lg font-semibold text-fg focus:outline-none"
              >
                {selected.title}
              </h2>
              <p className="mt-1 text-sm text-fg-2">
                {selected.company}
                {selected.location === null ? "" : ` · ${selected.location}`}
              </p>
            </div>
            <Evidence key={selected.posting_id} postingId={selected.posting_id} named={selectedName} />
            <div className="flex flex-wrap items-start gap-2">
              <button
                type="button"
                disabled={inFlight}
                aria-busy={inFlight}
                aria-label={`${selected.disputed ? "Withdraw flag" : "This is wrong"}: ${selectedName}`}
                title={
                  selected.disputed
                    ? "Withdraw your flag on this call."
                    : "Record that you think this call is wrong. The job stays filtered out."
                }
                onClick={() => {
                  onDispute(selected);
                }}
                className={BUTTON_LINE}
              >
                {selected.disputed ? "Withdraw flag" : "This is wrong"}
              </button>
              <details className="text-left">
                <summary
                  aria-label={`More actions: ${selectedName}`}
                  className="min-h-11 cursor-pointer rounded-sm px-3 py-3 text-sm font-medium text-fg-2 hover:bg-surface-3"
                >
                  More
                </summary>
                <div className="flex flex-col items-start gap-1 border-l border-divider pl-2">
                  {isSafeHttpUrl(url) && url !== null ? (
                    <a
                      href={url}
                      target="_blank"
                      rel="noopener noreferrer"
                      aria-label={`Open application: ${selectedName}`}
                      title={`Open ${applicationSite(url) ?? "the application site"} in a new tab.`}
                      className={BUTTON}
                    >
                      Open application
                    </a>
                  ) : null}
                  {selected.pdf_available ? (
                    <button
                      type="button"
                      aria-label={`Preview résumé: ${selectedName}`}
                      onClick={() => {
                        void openPdf(selected.posting_id).catch((caught: unknown) => {
                          push({
                            message:
                              caught instanceof Error ? caught.message : "Could not open the PDF.",
                            tone: "error",
                          });
                        });
                      }}
                      className={BUTTON}
                    >
                      Preview résumé
                    </button>
                  ) : null}
                  <button
                    type="button"
                    disabled={inFlight}
                    aria-busy={inFlight}
                    aria-label={`Record application anyway: ${selectedName}`}
                    title="You applied despite the filter. Moves it to the Applied page; undoable from the toast."
                    onClick={() => {
                      onApplied(selected);
                    }}
                    className={BUTTON}
                  >
                    Record application anyway
                  </button>
                </div>
              </details>
            </div>
          </section>
        )}
      </div>
    </div>
  );
}
