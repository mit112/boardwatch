import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import {
  clearJobFollowUp,
  getApplied,
  openPdf,
  reapply,
  setApplicationStatus,
  setJobFollowUp,
  unapply,
} from "../api/client";
import type { AppliedCounts, AppliedRow } from "../api/types";
import { ApplicationHistory } from "../components/ApplicationHistory";
import { ApplicationPace } from "../components/ApplicationPace";
import { ApplyReadiness } from "../components/ApplyReadiness";
import { DeskFrame, Panel } from "../components/desk/DeskFrame";
import type { RailItem } from "../components/desk/JobRail";
import { RecordList, type ListItem } from "../components/desk/RecordList";
import { JD_CHANGES_ID, SentRecord, sentLine } from "../components/SentRecord";
import { JdChanges } from "../components/JdChanges";
import { LeadAging } from "../components/LeadAging";
import { OutcomesPanel } from "../components/OutcomesPanel";
import { PostingLifetime } from "../components/PostingLifetime";
import { Withdrawals } from "../components/Withdrawals";
import { useSettled } from "../hooks/useSettled";
import type { ToastRequest } from "../hooks/useToasts";
import { applicationSite } from "../lib/applicationSite";
import {
  APPLIED_GROUPS,
  appliedFact,
  closedSetsApart,
  appliedGroupOf,
  defaultAppliedList,
  groupApplied,
  shortAppliedDate,
  type AppliedGroupKey,
  type AppliedListId,
} from "../lib/appliedGroups";
import {
  EM_DASH,
  formatDateWithYear,
  isSafeHttpUrl,
  pathFromFileUri,
} from "../lib/format";
import { INTERVIEW_STAGES } from "../lib/interviewStages";
import { matchesAppliedQuery, sortAppliedRows } from "../lib/sort";
import type { AppliedSortState } from "../lib/sort";

/*
 * The applied history. A job LEAVES the queue the moment it is marked applied, so this is the only
 * place the recorded applications can be read and corrected: what was applied to, when, whether the
 * job is still up, and which résumé went out.
 *
 * It is drawn on the same frame as the Jobs screen: the lists, the list, the record, and the panels
 * beside it. An application is always selected and selecting writes nothing.
 *
 * Its writes: the unmark is the queue's EXISTING inverse route (`unapply` -> `mark_job_unapplied`);
 * the follow-up writes `app_state` through a route keyed on the JOB, because most applications here
 * were IMPORTED and carry no posting the queue delivered; and the status select and the history's
 * note box write the APPLICATION, through `set_application_status` and the ledger — the same writer
 * `boardwatch track status` uses, so the page and the CLI record one lifecycle.
 */

/** How long the page waits before it says the history is slow and offers a retry. */
const SLOW_LOAD_MS = 8_000;
/** Holding `j` must not ask for the sent record and the history of every application passed. */
const SETTLE_MS = 120;
const RECORD_ID = "applied-record";
/** Quiet is the absence of an update. It says nothing of what the employer did. */
const QUIET_NOTE = "Nothing recorded on these for three weeks or more.";

/** The statuses the select offers, in lifecycle order. Must match the server's
 *  `SETTABLE_STATUSES`; the server refuses anything else, so a drift fails loudly. */
const SETTABLE_STATUSES = ["applied", "interviewing", "offer", "rejected", "withdrawn"] as const;

const FIELD =
  "h-8 w-full min-w-0 rounded-sm border border-control bg-surface px-2 text-sm text-fg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg disabled:text-fg-3";
/** A control on the list's toolbar: the field without its full width. */
const TOOL =
  "h-8 rounded-sm border border-control bg-surface px-2 text-sm text-fg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg";
const BUTTON =
  "inline-flex h-10 items-center justify-center rounded-sm border border-control px-4 text-sm font-medium text-fg hover:bg-surface-2 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg disabled:text-fg-3";
const LINK =
  "rounded-sm text-sm text-fg-2 underline underline-offset-4 hover:text-fg focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg";

/** The status in the words the record holds. "Rejected" is an EMPLOYER's answer to an application
 *  you sent, and says so. */
function statusWords(status: string): string {
  if (status === "rejected") return "Rejected by employer";
  return status === "" ? status : status.charAt(0).toUpperCase() + status.slice(1);
}

/** A text field off the wire, or an em dash. `== null` and never `=== null`: an older server omits
 *  a key entirely, so the read is `undefined` and a tightened guard would print "undefined". */
function text(value: string | null | undefined): string {
  return value == null || value === "" ? EM_DASH : value;
}

/** "Company · Place", leaving out what the server did not say. */
function metaOf(row: AppliedRow): string {
  return [row.company, row.location].filter((part) => part != null && part !== "").join(" · ");
}

/** The date an application was made, with its year; none is invented for a bare "interested". */
function appliedOn(row: AppliedRow): string {
  if (row.status === "interested") return "Not applied yet";
  const stamp = row.submitted_at ?? row.created_at ?? null;
  const day = formatDateWithYear(stamp);
  return day === EM_DASH ? "Not known" : day;
}

/** The job's standing, in words: closed carries its date, and `unverifiable` is never folded into
 *  either neighbour (D-324). */
function jobWords(row: AppliedRow): string {
  const status = row.posting_status ?? null;
  if (status === "closed") {
    const when = row.closed_at ?? null;
    return when == null ? "Closed" : `Closed ${formatDateWithYear(when)}`;
  }
  if (status === "open") return "Open";
  if (status === "unverifiable") return "Not checked";
  return "Not known";
}

/**
 * The title, linked at the board's own page where there is a safe URL to link at.
 *
 * `isSafeHttpUrl` is the app's ONE decision about a third-party URL (see `ApplyLink`): anything
 * that is not `http(s)` — a `javascript:` URL above all — is shown as inert text.
 */
function TitleCell({ row }: { row: AppliedRow }) {
  const label = text(row.title);
  const url = row.apply_url ?? null;
  if (!isSafeHttpUrl(url) || url === null) {
    return <span {...(url === null ? {} : { title: `Not an http(s) URL: ${url}` })}>{label}</span>;
  }
  return (
    <a
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      title={`Open ${applicationSite(url) ?? "the application site"} for this job, in a new tab.`}
      className="rounded-sm underline decoration-divider underline-offset-2 hover:text-fg hover:decoration-fg-2 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg"
    >
      {label}
    </a>
  );
}

/** A moment as a local calendar day, YYYY-MM-DD: the form `<input type="date">` reads. */
function localDay(at: number): string {
  const d = new Date(at);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${String(d.getFullYear())}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

/** What a status change carries besides the status: the day it happened and, for a move to
 *  `interviewing`, the stage (T397). */
export interface StatusWhen {
  occurred_at?: string;
  stage?: string;
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="flex min-w-0 flex-col gap-1 text-xs text-fg-3">
      {label}
      {children}
    </label>
  );
}

/**
 * The status, the day and the stage of the NEXT move, as labelled fields. The server decides what
 * is quiet (`row.quiet`); this only moves the status.
 *
 * A status outside the settable set (an attempt still at `interested`) is shown as itself, as a
 * disabled option, so the control never claims a value the row does not hold.
 */
function UpdateFields({
  row,
  busy,
  onChange,
}: {
  row: AppliedRow;
  busy: boolean;
  onChange: (row: AppliedRow, next: string, when: StatusWhen) => Promise<boolean>;
}) {
  const named = `${text(row.company)} — ${text(row.title)}`;
  const known = (SETTABLE_STATUSES as readonly string[]).includes(row.status);
  // Read once, when the record first renders: a date field whose default moved under the user's
  // hand at midnight would be worse than one a day stale.
  const [today] = useState(() => localDay(Date.now()));
  const submittedAt = row.submitted_at == null ? Number.NaN : Date.parse(row.submitted_at);
  const earliest = Number.isNaN(submittedAt) ? undefined : localDay(submittedAt);
  /* The day and stage the NEXT move carries. Empty means untouched: no date is sent and the
     server stamps the moment, so a tab left open past midnight never back-dates a move. A
     late-logged answer is dated when it came, so response times read true; the server refuses a
     day after today or before the last recorded change, and says why. Both reset after a move. */
  const [day, setDay] = useState("");
  const [stage, setStage] = useState("");
  return (
    <div className="grid max-w-[44rem] grid-cols-[repeat(auto-fill,minmax(10rem,1fr))] gap-4">
      <Field label="Status">
        <select
          value={row.status}
          disabled={busy}
          aria-busy={busy}
          aria-label={`Status of ${named}`}
          onChange={(event) => {
            const next = event.target.value;
            /* Cleared only once the move is written: a refused date keeps what was typed, so
               the person corrects one field rather than re-entering both. */
            void onChange(row, next, {
              ...(day === "" ? {} : { occurred_at: day }),
              ...(next === "interviewing" && stage !== "" ? { stage } : {}),
            }).then((moved) => {
              if (moved) {
                setDay("");
                setStage("");
              }
            });
          }}
          className={FIELD}
        >
          {known ? null : (
            <option value={row.status} disabled>
              {statusWords(row.status)}
            </option>
          )}
          {SETTABLE_STATUSES.map((status) => (
            <option key={status} value={status}>
              {statusWords(status)}
            </option>
          ))}
        </select>
      </Field>
      <Field label="Date">
        <input
          type="date"
          value={day === "" ? today : day}
          max={today}
          min={earliest}
          disabled={busy}
          aria-label={`Date: the next status change for ${named}`}
          onChange={(event) => {
            setDay(event.target.value);
          }}
          className={`${FIELD} tabular-nums`}
        />
      </Field>
      {row.status === "interviewing" ? null : (
        <Field label="Interview stage">
          <select
            value={stage}
            disabled={busy}
            aria-label={`Interview stage, if ${named} moves to interviewing`}
            onChange={(event) => {
              setStage(event.target.value);
            }}
            className={FIELD}
          >
            <option value="">None</option>
            {INTERVIEW_STAGES.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </Field>
      )}
    </div>
  );
}

/** Every member of the server's status catalog, zeros included, so a 0 here is a measurement
 *  rather than a bucket the reader has to guess was absent. */
function CountsCells({ counts }: { counts: AppliedCounts }) {
  /* `?? {}` and `?? 0`: a server older than a field omits it, and the block must draw the cells it
     CAN fill rather than blanking the page over the one it cannot. */
  const byStatus = counts.by_status ?? {};
  const cells: [string, string, string | undefined][] = [
    ["applications", (counts.total ?? 0).toLocaleString(), undefined],
    [
      "job closed",
      (counts.posting_closed ?? 0).toLocaleString(),
      "Applied, and the employer has since taken the requisition down. Counts only the attempts that still read as submitted — a withdrawn one is not an application waiting on anybody.",
    ],
    ...Object.entries(byStatus).map(
      ([status, count]): [string, string, string | undefined] => [
        status,
        (count ?? 0).toLocaleString(),
        undefined,
      ],
    ),
    /* "3 of 40", never a bare percentage: the rate over a denominator the reader cannot see is
       the figure most easily over-read. Drawn only when the server sent both halves. */
    ...(counts.responded == null || counts.submitted == null
      ? []
      : [
          [
            "responses",
            `${counts.responded.toLocaleString()} of ${counts.submitted.toLocaleString()}`,
            "Submitted applications an employer has answered, as you recorded them — interviewing, offer or rejected — out of every attempt still reading as submitted.",
          ] as [string, string, string | undefined],
        ]),
  ];
  return (
    <dl className="flex flex-wrap gap-x-8 gap-y-4">
      {cells.map(([label, value, note]) => (
        <div key={label} className="flex min-w-24 flex-col gap-1">
          <dt className="text-xs text-fg-3 first-letter:uppercase">{label}</dt>
          <dd className="text-lg text-fg tabular-nums" {...(note ? { title: note } : {})}>
            {value}
          </dd>
        </div>
      ))}
    </dl>
  );
}

/**
 * The follow-up: the date pinned to the job, and the control to drop it.
 *
 * **The write is on BLUR and on Enter, not on every keystroke.** A `<input type="date">` fires
 * `change` for every value that is momentarily COMPLETE, so typing the year after the month and
 * day fires at `0002-09-20`, `0020-09-20`, `0202-09-20` and only then `2026-09-20` — four writes
 * and four undo toasts for one intention, with the stored value decided by response ordering. The
 * input is therefore uncontrolled and remounted (`key`) whenever the STORED date changes, so it
 * always shows what the store holds without a keystroke being able to write an intermediate one.
 *
 * EVERY application gets the input, including one the queue never delivered: the write is keyed on
 * the job, which every application has, and the store has only ever held one date per job.
 */
function FollowUpFields({
  row,
  onCommit,
  onClear,
}: {
  row: AppliedRow;
  onCommit: (row: AppliedRow, date: string) => void;
  onClear: (row: AppliedRow) => void;
}) {
  const pinned = row.follow_up ?? null;
  const named = `${text(row.company)} — ${text(row.title)}`;
  return (
    <div className="grid max-w-[44rem] grid-cols-[repeat(auto-fill,minmax(10rem,1fr))] items-end gap-4">
      <Field label="Date">
        <input
          key={pinned ?? ""}
          type="date"
          defaultValue={pinned ?? ""}
          aria-label={`Date: follow up on ${named}`}
          onBlur={(event) => {
            onCommit(row, event.target.value);
          }}
          onKeyDown={(event) => {
            // Enter commits, so the keyboard path does not depend on moving focus away.
            if (event.key === "Enter") event.currentTarget.blur();
          }}
          className={`${FIELD} tabular-nums`}
        />
      </Field>
      <span>
        <button
          type="button"
          disabled={pinned == null}
          aria-label={`Clear follow-up for ${named}`}
          title="Remove this application's follow-up date."
          onClick={() => {
            onClear(row);
          }}
          className="inline-flex h-8 items-center rounded-sm border border-control px-3 text-sm text-fg hover:bg-surface-2 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg disabled:text-fg-3"
        >
          Clear
        </button>
      </span>
    </div>
  );
}

/** The facts of the record as one framed strip, each its own word. */
function Facts({ row }: { row: AppliedRow }) {
  const items: [string, string][] = [
    ["Applied", appliedOn(row)],
    ["Status", statusWords(row.status)],
    ["Job", jobWords(row)],
    ["Recorded by", row.source == null || row.source === "" ? "Not known" : statusWords(row.source)],
  ];
  return (
    <dl className="grid w-fit grid-cols-2 rounded-md border border-divider sm:grid-cols-4">
      {items.map(([label, value], index) => (
        <div key={label} className={`px-5 py-3 ${index > 0 ? "sm:border-l sm:border-divider" : ""}`}>
          <dt className="text-xs text-fg-3">{label}</dt>
          <dd className="text-sm font-medium text-fg">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

/** The opened application: what can be changed about it, and the actions. */
function RecordPanel({
  row,
  busy,
  onStatus,
  onFollowUp,
  onClearFollowUp,
  onUnmark,
  onOpenPdf,
}: {
  row: AppliedRow;
  busy: boolean;
  onStatus: (row: AppliedRow, next: string, when: StatusWhen) => Promise<boolean>;
  onFollowUp: (row: AppliedRow, date: string) => void;
  onClearFollowUp: (row: AppliedRow) => void;
  onUnmark: (row: AppliedRow) => void;
  onOpenPdf: (postingId: number) => void;
}) {
  /* The absolute path behind the delivered PDF, which is what both the macOS and the Windows
     upload dialog accept pasted. `pathFromFileUri` guards `== null`, so a server that never
     learned to send `pdf_uri` costs the tooltip and nothing else. */
  const pdfPath = pathFromFileUri(row.pdf_uri ?? null);
  const postingId = row.posting_id ?? null;
  return (
    <section
      aria-label="Application record"
      className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-md border border-frame bg-surface"
    >
      <div className="flex min-h-0 flex-1 flex-col gap-6 overflow-auto px-8 py-6 min-[2100px]:px-12 min-[2100px]:py-8">
        <header>
          <h2 className="max-w-[44ch] text-lg leading-snug font-semibold text-balance text-fg">
            <TitleCell row={row} />
          </h2>
          <p className="mt-1 text-sm text-fg-2">{metaOf(row)}</p>
        </header>
        <Facts row={row} />
        <section aria-label="Update" className="flex flex-col gap-3">
          <h3 className="text-sm font-semibold text-fg">Update</h3>
          <UpdateFields row={row} busy={busy} onChange={onStatus} />
        </section>
        <section aria-label="Follow-up" className="flex flex-col gap-3">
          <h3 className="text-sm font-semibold text-fg">Follow-up</h3>
          <FollowUpFields row={row} onCommit={onFollowUp} onClear={onClearFollowUp} />
        </section>
      </div>
      <div
        role="group"
        aria-label="Actions"
        className="flex flex-none flex-wrap items-center gap-3 border-t border-frame bg-surface px-6 py-3"
      >
        {/* Offered exactly when `GET /api/pdf/<posting_id>` would serve it: the server probes the
            canonical artifact, and there is no posting id to ask with on a row the queue never
            delivered. */}
        {row.pdf_available === true && postingId != null ? (
          <button
            type="button"
            title={
              pdfPath == null
                ? "Opens inline, in a new tab."
                : `Opens inline, in a new tab · ${pdfPath}`
            }
            onClick={() => {
              onOpenPdf(postingId);
            }}
            className={BUTTON}
          >
            Open PDF
          </button>
        ) : null}
        {postingId == null ? (
          /* No posting id, so there is nothing to act on. Said in words rather than left as a
             missing button the reader cannot account for. */
          <span className="text-xs text-fg-3">Never delivered, so nothing to undo.</span>
        ) : row.can_unmark === true ? (
          <button
            type="button"
            disabled={busy}
            aria-busy={busy}
            title="Takes back a record made by mistake. The status becomes ‘withdrawn’ — exactly what choosing Withdrawn in the status menu does — the history keeps ‘applied, then withdrawn’, nothing is deleted, and the job returns to your list. Undoable from the toast."
            onClick={() => {
              onUnmark(row);
            }}
            className={BUTTON}
          >
            Undo this record
          </button>
        ) : (
          /* The write is per JOB — it withdraws the job's LATEST attempt — so on any other attempt
             the control would act on a row the reader did not click. The server's own answer
             decides (`can_unmark`), and `=== true` withholds it for a server that never learned to
             send the field. */
          <span className="text-xs text-fg-3">Only the latest attempt can be undone.</span>
        )}
      </div>
    </section>
  );
}

export function AppliedPage({ push }: { push: (request: ToastRequest) => void }) {
  const [rows, setRows] = useState<AppliedRow[] | null>(null);
  const [counts, setCounts] = useState<AppliedCounts | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  /* Newest first, which is the order the payload already arrives in — so the default sort agrees
     with the server rather than re-ordering the list on first paint. */
  const [sort, setSort] = useState<AppliedSortState>({ key: "date", direction: "desc" });
  /* The applications a write is in flight for. Drives the button's disabled + `aria-busy` state,
     so a click has visible feedback before the round trip returns (Nielsen #1). */
  const [busy, setBusy] = useState<ReadonlySet<number>>(new Set());
  /* The list on screen. Set when the first read lands, so a write that moves the selected
     application to another list can follow it there. */
  const [chosen, setList] = useState<AppliedListId | null>(null);
  /* The application the reader chose. The record shown is derived from it, so selecting writes
     nothing and a row that left the list falls back to the first one. */
  const [selectedId, setSelectedId] = useState<number | null>(null);
  /* Set by the "See what changed" button: Numbers must be on screen before it can scroll. */
  const wantChanges = useRef(false);
  /* Set by "Go to": the list must be on screen before its row can take the focus. */
  const wantRow = useRef(false);

  const load = useCallback(
    () =>
      getApplied()
        .then((response) => {
          setRows(response.rows);
          setCounts(response.counts);
          setList((current) => current ?? defaultAppliedList(groupApplied(response.rows)));
          setError(null);
        })
        .catch((caught: unknown) => {
          setError(
            caught instanceof Error ? caught.message : "Could not load the applied history.",
          );
        }),
    [],
  );

  /*
   * A read that is taking too long says so, and offers a retry, while the layout holds — the page
   * used to print "Loading…" for as long as the server took, which on a stale viewer was minutes
   * (the read path itself was fixed in the store; a viewer started before that fix still has it).
   * `slow` is set from a timer's callback, never synchronously in the effect.
   */
  const [attempt, setAttempt] = useState(0);
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    void load();
    const timer = window.setTimeout(() => {
      setSlow(true);
    }, SLOW_LOAD_MS);
    return () => {
      window.clearTimeout(timer);
    };
  }, [load, attempt]);
  const retry = useCallback(() => {
    setError(null);
    setSlow(false);
    setAttempt((current) => current + 1);
  }, []);

  const mark = useCallback(
    (id: number, inFlight: boolean) => {
      setBusy((current) => {
        const next = new Set(current);
        if (inFlight) next.add(id);
        else next.delete(id);
        return next;
      });
    },
    [],
  );

  /*
   * The optimistic half of a follow-up, patched on the JOB and not on the row. The store holds ONE
   * date per job (`queue.followup.<job_id>`), so a job with two attempts shows two rows that must
   * move together — patching only the clicked row would put two dates on screen for one stored
   * value.
   */
  const applyFollowUp = useCallback((jobId: number, value: string | null) => {
    setRows((current) =>
      current === null
        ? current
        : current.map((row) => (row.job_id === jobId ? { ...row, follow_up: value } : row)),
    );
  }, []);

  /*
   * Pin a follow-up date, or drop one, on the JOB — the id every row here has, and the id the
   * store has always keyed the date under. The undo restores the PREVIOUS value through the same
   * two routes rather than repainting the row, so a toast that says it put the old date back has
   * actually written it: the rule `unapply` established for the applied toast.
   *
   * `load()` follows a settled write because the band's `follow_up_due` is the SERVER's figure,
   * counted once per job and gated on the submitted statuses — a client-side recount here would
   * be a second copy of that rule, and this page already refetches after its other write.
   */
  const writeFollowUp = useCallback(
    (row: AppliedRow, next: string | null) => {
      /*
       * An EMPTY value writes nothing, and clearing is the button beside the input. A date input
       * reports `value === ""` for any incomplete date, so routing "" to a clear would let an
       * in-progress edit silently drop the stored date and then write a second one.
       */
      if (next === "") return;
      const previous = row.follow_up ?? null;
      if (previous === next) return;
      applyFollowUp(row.job_id, next);
      const named = `${text(row.company)} — ${text(row.title)}`;
      const write = (value: string | null): Promise<unknown> =>
        value === null ? clearJobFollowUp(row.job_id) : setJobFollowUp(row.job_id, value);
      void write(next)
        .then(() => {
          push({
            message:
              next === null
                ? `Cleared the follow-up on ${named}`
                : `Follow up on ${named} on ${next}`,
            undo: () => {
              applyFollowUp(row.job_id, previous);
              void write(previous)
                .then(() => load())
                .catch((caught: unknown) => {
                  applyFollowUp(row.job_id, next);
                  push({
                    message:
                      caught instanceof Error
                        ? caught.message
                        : "Could not undo that follow-up.",
                    tone: "error",
                  });
                });
            },
          });
          return load();
        })
        .catch((caught: unknown) => {
          applyFollowUp(row.job_id, previous);
          push({
            message:
              caught instanceof Error
                ? caught.message
                : "The write failed and the date was restored.",
            tone: "error",
          });
        });
    },
    [applyFollowUp, load, push],
  );

  /** Clearing is its own control, so it is its own callback rather than an inline arrow that
   *  would be a new identity on every render of every row. */
  const onClearFollowUp = useCallback(
    (row: AppliedRow) => {
      writeFollowUp(row, null);
    },
    [writeFollowUp],
  );

  /*
   * The page's one write: the queue's EXISTING `unapplied` route, whose undo is the queue's
   * existing `applied` route. Both refetch rather than patching the row in place, so the band and
   * the row always agree and the count logic lives in exactly one place — the server.
   *
   * `outcome === "unchanged"` is reported as itself. `mark_job_unapplied` answers that for an
   * attempt that does not read as applied (still `interested`, already `withdrawn`), and a toast
   * claiming a withdrawal there would be a false statement about what the click did.
   */
  const onUnmark = useCallback(
    (row: AppliedRow) => {
      const postingId = row.posting_id;
      if (postingId == null) return;
      mark(row.application_id, true);
      void unapply(postingId)
        .then((result) => {
          if (result.outcome === "unchanged") {
            push({
              message: `Nothing to undo for ${text(row.company)} — that attempt is not recorded as submitted.`,
            });
            return;
          }
          push({
            message: `Undid the record for ${text(row.company)} — ${text(row.title)}. Its status is now withdrawn and the job is back on your list. Undo records it again.`,
            undo: () => {
              void reapply(postingId)
                .then(() => load())
                .catch((caught: unknown) => {
                  push({
                    message:
                      caught instanceof Error
                        ? caught.message
                        : "Could not record that application again.",
                    tone: "error",
                  });
                });
            },
          });
          return load();
        })
        .catch((caught: unknown) => {
          push({
            message:
              caught instanceof Error
                ? caught.message
                : "Could not undo that record.",
            tone: "error",
          });
        })
        .finally(() => {
          mark(row.application_id, false);
        });
    },
    [push, load, mark],
  );

  /*
   * Move one application's status. Optimistic on the row, so the select does not snap back while
   * the round trip runs; the refetch after settles the row AND the band, whose counts are the
   * server's. The undo writes the previous status back through the same route — a real write, as
   * every undo on this page is — and is offered only when that status is one the route accepts.
   */
  const onStatus = useCallback(
    (row: AppliedRow, next: string, when?: StatusWhen): Promise<boolean> => {
      const previous = row.status;
      if (next === previous) return Promise.resolve(false);
      const named = `${text(row.company)} — ${text(row.title)}`;
      const patch = (status: string) => {
        setRows((current) =>
          current === null
            ? current
            : current.map((candidate) =>
                candidate.application_id === row.application_id
                  ? { ...candidate, status }
                  : candidate,
              ),
        );
      };
      patch(next);
      mark(row.application_id, true);
      return setApplicationStatus(row.application_id, next, undefined, when)
        .then((result) => {
          if (result.outcome === "unchanged") {
            push({ message: `${named} was already ${next}.` });
          } else {
            /* The status the write REPLACED, as the server read it inside the transaction — not
               the one this page last fetched, which another tab or the CLI may have moved. */
            const replaced = result.from_status ?? previous;
            const undoable = (SETTABLE_STATUSES as readonly string[]).includes(replaced);
            push({
              message: `${named}: ${replaced} → ${next}`,
              ...(undoable
                ? {
                    undo: () => {
                      void setApplicationStatus(
                        row.application_id,
                        replaced,
                        undefined,
                        undefined,
                        true,
                      )
                        .then(() => load())
                        .catch((caught: unknown) => {
                          push({
                            message:
                              caught instanceof Error
                                ? caught.message
                                : "Could not put that status back.",
                            tone: "error",
                          });
                        });
                    },
                  }
                : {}),
            });
          }
          return load().then(() => true);
        })
        .catch((caught: unknown) => {
          patch(previous);
          push({
            message:
              caught instanceof Error ? caught.message : "Could not change that status.",
            tone: "error",
          });
          return false;
        })
        .finally(() => {
          mark(row.application_id, false);
        });
    },
    [load, mark, push],
  );

  const onHistoryError = useCallback(
    (message: string) => {
      push({ message, tone: "error" });
    },
    [push],
  );
  const onNoted = useCallback(() => {
    void load();
  }, [load]);
  const onOpenPdf = useCallback(
    (postingId: number) => {
      void openPdf(postingId).catch((caught: unknown) => {
        push({
          message: caught instanceof Error ? caught.message : "Could not open the PDF.",
          tone: "error",
        });
      });
    },
    [push],
  );

  const all = useMemo(() => groupApplied(rows ?? []), [rows]);
  /* The search reads every list, so a miss here can say where the matches are. */
  const matched = useMemo(() => {
    const needle = query.trim();
    return groupApplied((rows ?? []).filter((candidate) => matchesAppliedQuery(candidate, needle)));
  }, [rows, query]);
  const listKey: AppliedGroupKey | null = chosen === null || chosen === "numbers" ? null : chosen;
  /*
   * A status, a note or a follow-up date can move the application on screen to another list. The
   * page follows it there, and back if the write is refused, so the record never turns into some
   * other application under the reader's hand. Set while drawing, not in an effect: one draw with
   * another row would throw away what was typed in the record.
   */
  const [shown, setShown] = useState<{ id: number; list: AppliedGroupKey } | null>(null);
  const held = shown === null ? undefined : rows?.find((entry) => entry.application_id === shown.id);
  if (shown !== null && held !== undefined && listKey === shown.list && appliedGroupOf(held) !== listKey) {
    const moved = appliedGroupOf(held);
    setList(moved);
    setSelectedId(shown.id);
    setShown({ id: shown.id, list: moved });
  }
  const visible = useMemo(
    () => (listKey === null ? [] : sortAppliedRows(matched[listKey], sort)),
    [matched, listKey, sort],
  );

  /* An application is always selected once the list has rows: the reader's choice, else the first. */
  const row = visible.find((entry) => entry.application_id === selectedId) ?? visible[0] ?? null;
  const rowId = row?.application_id ?? null;
  if (rowId !== null && listKey !== null && (shown?.id !== rowId || shown.list !== listKey)) {
    setShown({ id: rowId, list: listKey });
  }
  const settledId = useSettled(rowId, SETTLE_MS);
  const settled = (rows ?? []).find((entry) => entry.application_id === settledId) ?? null;

  const select = useCallback((entry: AppliedRow) => {
    setSelectedId(entry.application_id);
  }, []);
  const pickList = useCallback((id: AppliedListId) => {
    setList(id);
    setSelectedId(null);
  }, []);
  const showChanges = useCallback(() => {
    wantChanges.current = true;
    setList("numbers");
  }, []);
  useEffect(() => {
    if (chosen !== "numbers" || !wantChanges.current) return;
    wantChanges.current = false;
    const section = document.getElementById(JD_CHANGES_ID);
    section?.scrollIntoView?.({ block: "start" });
    section?.focus({ preventScroll: true });
  }, [chosen]);

  useEffect(() => {
    if (!wantRow.current || rowId === null) return;
    wantRow.current = false;
    document.querySelector<HTMLElement>(`[data-row-id="${String(rowId)}"]`)?.focus();
  }, [chosen, rowId]);

  if (error !== null) {
    // Announced, not merely printed: this replaces the whole page with no other signal.
    return (
      <div
        role="alert"
        className="m-6 flex max-w-xl flex-col items-start gap-3 rounded-md border border-frame bg-surface p-6"
      >
        <h2 className="text-lg text-fg">Your applied history could not be loaded.</h2>
        <p className="text-sm text-fg-2">
          Nothing was changed. Trying again usually works; your jobs are unaffected.
        </p>
        <p className="text-xs text-fg-3">{error}</p>
        <button
          type="button"
          onClick={retry}
          className="inline-flex h-8 items-center rounded-sm bg-primary px-4 text-sm font-semibold text-on-primary hover:bg-primary-strong"
        >
          Try again
        </button>
      </div>
    );
  }
  if (rows === null || counts === null || chosen === null) {
    return (
      <div aria-busy="true" className="flex flex-col gap-3 p-6">
        <p role="status" className="text-sm text-fg-2">
          {slow
            ? "Still loading your applied history — this is taking longer than usual."
            : "Loading your applied history…"}
        </p>
        <span className="skeleton h-16 w-full max-w-2xl" />
        <span className="skeleton h-64 w-full" />
        {slow ? (
          <span className="flex flex-wrap items-center gap-3 text-sm text-fg-2">
            <button
              type="button"
              onClick={retry}
              className="inline-flex h-8 items-center rounded-sm border border-control px-4 text-sm text-fg hover:bg-surface-2"
            >
              Try again
            </button>
            Your jobs are unaffected; the Jobs page works while this loads.
          </span>
        ) : null}
      </div>
    );
  }

  const items: RailItem<AppliedListId>[] = [
    ...APPLIED_GROUPS.map(({ key, label }) => ({
      id: key,
      label,
      group: "Applications",
      count: all[key].length,
    })),
    { id: "numbers", label: "Numbers", group: "Look back", count: null },
  ];

  const showClosed = listKey !== null && closedSetsApart(all[listKey]);
  const itemOf = (entry: AppliedRow): ListItem => ({
    id: entry.application_id,
    title: text(entry.title),
    meta: metaOf(entry),
    when: shortAppliedDate(entry),
    fact:
      listKey === null
        ? null
        : (() => {
            const fact = appliedFact(entry, listKey, showClosed);
            return fact === null ? null : { text: fact, tone: "plain" as const };
          })(),
  });

  const elsewhere = APPLIED_GROUPS.filter(
    ({ key }) => key !== listKey && matched[key].length > 0,
  );
  const needle = query.trim();
  const empty =
    rows.length === 0 ? (
      <>
        Nothing applied yet — mark a job applied from the queue, or run{" "}
        <code className="font-mono text-[0.8125rem]">boardwatch track add &lt;posting_id&gt;</code>.
      </>
    ) : needle !== "" ? (
      <span className="flex flex-col items-center gap-3">
        <span>
          No application matches that search in this list. Clear the search to bring the rows
          back.
        </span>
        {elsewhere.map(({ key, label }) => (
          <span key={key} className="flex items-center gap-3">
            <span>{`${matched[key].length.toLocaleString()} ${matched[key].length === 1 ? "match" : "matches"} in ${label}`}</span>
            <button
              type="button"
              onClick={() => {
                // The button leaves with the empty list, so the focus goes to the first match.
                wantRow.current = true;
                pickList(key);
              }}
              className={LINK}
            >
              {`Go to ${label}`}
            </button>
          </span>
        ))}
      </span>
    ) : (
      "Nothing in this list."
    );

  const toolbar = (
    <>
      <input
        type="search"
        aria-label="Search applications"
        placeholder="Search applications"
        value={query}
        onChange={(event) => {
          setQuery(event.target.value);
        }}
        className={`${TOOL} min-w-0 flex-1 px-3 placeholder:text-fg-3`}
      />
      <select
        aria-label="Order"
        value={`${sort.key}:${sort.direction}`}
        onChange={(event) => {
          const [key, direction] = event.target.value.split(":") as [
            AppliedSortState["key"],
            AppliedSortState["direction"],
          ];
          setSort({ key, direction });
        }}
        className={`${TOOL} flex-none`}
      >
        <option value="date:desc">Newest</option>
        <option value="date:asc">Oldest</option>
        <option value="company:asc">Company</option>
        <option value="follow_up:asc">Follow-up</option>
      </select>
      {needle === "" ? null : (
        <span role="status" className="sr-only">
          {`${visible.length.toLocaleString()} in this list`}
        </span>
      )}
    </>
  );

  const focusRecord = () => {
    document.getElementById(RECORD_ID)?.focus();
  };
  const onRecordKey = (event: React.KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== "Escape" || event.metaKey || event.ctrlKey || event.altKey) return;
    if ((event.target as HTMLElement).tagName === "SELECT") return;
    document.querySelector<HTMLElement>(`[data-row-id="${String(rowId)}"]`)?.focus();
  };

  const named = (entry: AppliedRow) => `${text(entry.company)} — ${text(entry.title)}`;
  const sideReady = row !== null && settled !== null && settled.application_id === row.application_id;

  const numbers = (
    <div className="flex flex-col gap-4 min-[2100px]:gap-6">
      <Panel title="Application counts">
        <CountsCells counts={counts} />
      </Panel>
      <div className="grid grid-cols-1 items-start gap-4 *:min-w-0 min-[1400px]:grid-cols-2 min-[2100px]:gap-6">
        <ApplicationPace rows={rows} />
        <div className="flex flex-col gap-4 min-[2100px]:gap-6">
          <ApplyReadiness rows={rows} />
          <LeadAging />
        </div>
        <OutcomesPanel refresh={rows} />
        <Withdrawals refresh={rows} />
        <PostingLifetime />
        <JdChanges refresh={rows} />
      </div>
    </div>
  );

  return (
    <DeskFrame
      title="Applied"
      railLabel="Application lists"
      items={items}
      current={chosen}
      onSelect={pickList}
      list={
        <RecordList
          key={chosen}
          label={APPLIED_GROUPS.find(({ key }) => key === listKey)?.label ?? "Applications"}
          rows={visible}
          itemOf={itemOf}
          selectedId={rowId}
          onSelect={select}
          onEnter={focusRecord}
          toolbar={toolbar}
          {...(listKey === "quiet" ? { note: QUIET_NOTE } : {})}
          empty={empty}
        />
      }
      record={
        row === null ? (
          <p className="self-start p-6 text-sm text-fg-2">No application to show.</p>
        ) : (
          <div
            id={RECORD_ID}
            tabIndex={-1}
            onKeyDown={onRecordKey}
            className="flex min-h-0 flex-1 flex-col rounded-md focus:outline-none focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-fg"
          >
            <RecordPanel
              key={row.application_id}
              row={row}
              busy={busy.has(row.application_id)}
              onStatus={onStatus}
              onFollowUp={writeFollowUp}
              onClearFollowUp={onClearFollowUp}
              onUnmark={onUnmark}
              onOpenPdf={onOpenPdf}
            />
          </div>
        )
      }
      side={
        row === null ? null : (
          <>
            <Panel title="What was sent">
              {!sideReady ? null : settled.sent == null ? (
                <p className="text-sm text-fg-2">No record of what was sent.</p>
              ) : (
                <div className="flex flex-col gap-3">
                  <p className="text-sm text-fg">{sentLine(settled.sent)}</p>
                  <SentRecord
                    key={settled.application_id}
                    applicationId={settled.application_id}
                    revision={settled.last_activity_at ?? null}
                    onError={onHistoryError}
                    showLine={false}
                    onShowChanges={showChanges}
                  />
                </div>
              )}
            </Panel>
            <Panel title="History">
              {!sideReady ? null : (
                <ApplicationHistory
                  key={settled.application_id}
                  applicationId={settled.application_id}
                  revision={settled.last_activity_at ?? null}
                  named={named(settled)}
                  onNoted={onNoted}
                  onError={onHistoryError}
                />
              )}
            </Panel>
          </>
        )
      }
      {...(chosen === "numbers" ? { whole: numbers } : {})}
    />
  );
}
