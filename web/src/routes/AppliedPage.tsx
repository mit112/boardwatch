import { applicationSite } from "../lib/applicationSite";
import { INTERVIEW_STAGES } from "../lib/interviewStages";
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
import { Drilldown } from "../components/Drilldown";
import { ApplyReadiness } from "../components/ApplyReadiness";
import { LeadAging } from "../components/LeadAging";
import { OutcomesPanel } from "../components/OutcomesPanel";
import { Withdrawals } from "../components/Withdrawals";
import { JdChanges } from "../components/JdChanges";
import { SentRecord, sentLine } from "../components/SentRecord";
import { PostingLifetime } from "../components/PostingLifetime";
import { Badge } from "../components/Badge";
import { FollowUpBadge } from "../components/FollowUpBadge";
import type { ToastRequest } from "../hooks/useToasts";
import {
  EM_DASH,
  formatDateWithYear,
  isFollowUpDue,
  isSafeHttpUrl,
  pathFromFileUri,
} from "../lib/format";
import { groupApplied } from "../lib/appliedGroups";
import { matchesAppliedQuery, sortAppliedRows } from "../lib/sort";
import type { AppliedSortState } from "../lib/sort";

/*
 * The applied history: the third page, and the only read-only one.
 *
 * A lead LEAVES the queue the moment it is marked applied, so before this page the recorded
 * applications were reachable only from `boardwatch track` or by reading the `_applied/` folder
 * tree. What it has to answer, with the page open during a recruiter call, is four things at once:
 * what was applied to, when, whether the requisition is still up, and which résumé went out.
 *
 * Its writes: the unmark is the queue's EXISTING inverse route (`unapply` -> `mark_job_unapplied`);
 * the follow-up writes `app_state` through a route keyed on the JOB, because most applications here
 * were IMPORTED and carry no posting the queue delivered; and the status select and the history's
 * note box write the APPLICATION, through `set_application_status` and the ledger — the same writer
 * `boardwatch track status` uses, so the page and the CLI record one lifecycle.
 */

/** The statuses the select offers, in lifecycle order. Must match the server's
 *  `SETTABLE_STATUSES`; the server refuses anything else, so a drift fails loudly. */
/** How long the page waits before it says the history is slow and offers a retry. */
const SLOW_LOAD_MS = 8_000;

const SETTABLE_STATUSES = ["applied", "interviewing", "offer", "rejected", "withdrawn"] as const;

/** The band's two filters. One at a time: "follow-up due" and "no update recorded" answer different
 *  questions, and AND-ing them would empty the list for a reason no cell names. */
type AppliedFacet = "due" | "quiet";

/** The date every row is read by. `submitted_at` is when the application was MADE; `created_at`
 *  only stands in where the first is absent, which is an attempt that never reached `applied`. */
function appliedLabel(row: AppliedRow): string {
  // A bare "interested" was never applied: no date is invented for it.
  if (row.status === "interested") return EM_DASH;
  const stamp = row.submitted_at ?? row.created_at ?? null;
  // WITH the year: this list spans years and is sorted by this column, so a label without one
  // prints the same text for two applications twelve months apart.
  return formatDateWithYear(stamp);
}

/** The status in the words the record holds, except a bare `interested`, which says it is not an
 *  application yet. */
function statusWords(status: string): string {
  if (status === "interested") return "Interested \u2014 not applied yet";
  return status === "" ? status : status.charAt(0).toUpperCase() + status.slice(1);
}

/** A text field off the wire, or an em dash. `== null` and never `=== null`: an older server omits
 *  a key entirely, so the read is `undefined` and a tightened guard would print "undefined". */
function text(value: string | null | undefined): string {
  return value == null || value === "" ? EM_DASH : value;
}

/**
 * The title, linked at the board's own page where there is a safe URL to link at.
 *
 * `apply_url` was emitted and rendered nowhere, so an applied row offered no route back to the
 * requisition — which is what a reader on a recruiter call reaches for first. The TITLE carries it
 * rather than a fourth button: it already names the lead, so the link needs no second label and the
 * row grows no control.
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
      title={`Open ${applicationSite(url) ?? "the application site"} for this posting, in a new tab.`}
      className="rounded-sm underline decoration-divider underline-offset-2 transition-colors duration-[120ms] ease-snap hover:decoration-fg-2 hover:text-fg"
    >
      {label}
    </a>
  );
}

/**
 * The posting's standing, in WORDS. A closed posting carries "closed" plus the date it went down,
 * never a colour and never a colour plus an icon (SC 1.4.1) — the reader has to be able to tell a
 * dead requisition from a live one in a screenshot, in a high-contrast theme, and read aloud.
 *
 * `unverifiable` is rendered as itself and never collapsed into either neighbour: it means the
 * posting is open on a board nothing currently enumerates, so "still open" was never measured
 * (D-324). Saying "open" there would assert a measurement nobody took.
 */
function PostingStanding({ row }: { row: AppliedRow }) {
  const status = row.posting_status ?? null;
  /* `null` is the server not knowing, and `open` is the common case: neither sets a row apart. */
  if (status === "closed") {
    const when = row.closed_at ?? null;
    return (
      <Badge
        label={when == null ? "closed" : `closed ${formatDateWithYear(when)}`}
        emphasis="strong"
        reason="The employer has taken this requisition down since the application was sent."
      />
    );
  }
  if (status === "unverifiable") {
    return (
      <Badge
        label="unverifiable"
        reason="Listed on a board that boardwatch does not scan, so it never checked whether this role is still open."
      />
    );
  }
  return null;
}

/** Whole days since an ISO timestamp, on this machine's clock. */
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

function daysSince(iso: string | null | undefined): number | null {
  if (iso == null) return null;
  const at = Date.parse(iso);
  if (Number.isNaN(at)) return null;
  return Math.floor((Date.now() - at) / 86_400_000);
}

/**
 * The status, as a select that moves it. The server decides what is quiet (`row.quiet`); this
 * only words it, with the days counted from the last thing logged.
 *
 * A status outside the settable set (an attempt still at `interested`) is shown as itself, as a
 * disabled option, so the control never claims a value the row does not hold.
 */
function StatusCell({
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
  // Read once, when the row first renders: a date field whose default moved under the user's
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
  const control = "min-h-11 rounded-sm border border-control bg-surface px-2 text-sm text-fg";
  return (
    <span className="flex flex-wrap items-center gap-2">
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
        className="min-h-11 rounded-sm border border-control bg-surface px-2 text-sm text-fg"
      >
        {known ? null : (
          <option value={row.status} disabled>
            {row.status}
          </option>
        )}
        {SETTABLE_STATUSES.map((status) => (
          <option key={status} value={status}>
            {/* "rejected" is an EMPLOYER's answer to an application you sent — said, because the
                other page by that name was ours and is now "Filtered out". */}
            {status === "rejected" ? "rejected by employer" : status}
          </option>
        ))}
      </select>
      <label className="flex items-center gap-1 text-sm text-fg-2">
        Dated
        <input
          type="date"
          value={day === "" ? today : day}
          max={today}
          min={earliest}
          disabled={busy}
          aria-label={`Dated: the next status change for ${named}`}
          onChange={(event) => {
            setDay(event.target.value);
          }}
          className={control}
        />
      </label>
      {row.status === "interviewing" ? null : (
        <label className="flex items-center gap-1 text-sm text-fg-2">
          Stage
          <select
            value={stage}
            disabled={busy}
            aria-label={`Interview stage, if ${named} moves to interviewing`}
            onChange={(event) => {
              setStage(event.target.value);
            }}
            className={control}
          >
            <option value="">—</option>
            {INTERVIEW_STAGES.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
      )}
    </span>
  );
}

/** One filter on the toolbar: a real `<button>` with `aria-pressed`, in the app's active idiom
 *  (fill, inset bar, brighter text — never colour alone, SC 1.4.1). The accessible name starts
 *  with the visible label and value, so Label in Name holds (SC 2.5.3). */
function FacetChip({
  label,
  value,
  pressed,
  title,
  onToggle,
}: {
  label: string;
  value: number;
  pressed: boolean;
  title: string;
  onToggle: () => void;
}) {
  return (
    <button
      type="button"
      aria-pressed={pressed}
      aria-label={`${label} ${value.toLocaleString()} — ${
        pressed ? "showing only these, activate to clear" : "show only these"
      }`}
      title={title}
      onClick={onToggle}
      className={`inline-flex min-h-9 items-center gap-2 rounded-sm border px-3 text-sm transition-colors duration-[120ms] ease-snap ${
        pressed
          ? "border-fg bg-surface-3 font-semibold text-fg"
          : "border-control text-fg-2 hover:bg-surface-2"
      }`}
    >
      <span aria-hidden="true" className="first-letter:uppercase">
        {label}
      </span>
      <span aria-hidden="true" className="tabular-nums">
        {value.toLocaleString()}
      </span>
    </button>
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
      "posting closed",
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
    <section aria-label="Application counts">
      <dl className="flex flex-wrap gap-x-6 gap-y-3">
        {cells.map(([label, value, note]) => (
          <div key={label} className="flex min-w-24 flex-col gap-1">
            <dt className="text-xs text-fg-3">{label}</dt>
            <dd className="text-lg text-fg tabular-nums" {...(note ? { title: note } : {})}>
              {value}
            </dd>
          </div>
        ))}
      </dl>
    </section>
  );
}

function RowAction({
  label,
  title,
  busy,
  onClick,
  ariaLabel,
  disabled = false,
}: {
  label: string;
  title: string;
  busy: boolean;
  onClick: () => void;
  /* Names the row in the accessible name. A column of 60 buttons all called "Clear" tells a
     screen-reader reader nothing about which application it would act on. */
  ariaLabel?: string;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={busy || disabled}
      aria-busy={busy}
      {...(ariaLabel ? { "aria-label": ariaLabel } : {})}
      title={title}
      className="inline-flex min-h-11 items-center rounded-sm border border-control px-3 text-sm text-fg-2 transition-colors duration-150 ease-in-out hover:border-fg-2 hover:text-fg disabled:text-fg-3"
    >
      {label}
    </button>
  );
}

/**
 * The follow-up column: what is pinned, and the controls to pin or drop it.
 *
 * This is the surface the feature was missing. A follow-up survives `mark_job_applied` in the
 * store, but `queue_payload` is built on `delivered_unapplied` — so an applied lead was in neither
 * lane and nothing showed its date or let the owner set one, while the applied lead ("applied
 * 09-17, chase on 10-01") is exactly the one a follow-up is for.
 *
 * **The write is on BLUR and on Enter, not on every keystroke.** A `<input type="date">` fires
 * `change` for every value that is momentarily COMPLETE, so typing the year after the month and
 * day fires at `0002-09-20`, `0020-09-20`, `0202-09-20` and only then `2026-09-20` — four writes
 * and four undo toasts for one intention, with the stored value decided by response ordering. The
 * input is therefore uncontrolled and remounted (`key`) whenever the STORED date changes, so it
 * always shows what the store holds without a keystroke being able to write an intermediate one.
 *
 * EVERY row gets the input, including one the queue never delivered: the write is keyed on the
 * job, which every application has, and the store has only ever held one date per job. This is
 * unlike the unmark beside it, which really does need a delivered posting id.
 */
function FollowUpCell({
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
    <span className="flex flex-wrap items-center gap-2">
      {/* No visible label per row — the column header names the field and 60 repeated "Follow up
          on" labels would be noise — so the accessible name carries the company and the title,
          which is what tells a screen-reader reader WHICH row this input belongs to. */}
      <input
        key={pinned ?? ""}
        type="date"
        defaultValue={pinned ?? ""}
        aria-label={`Follow up on ${named}`}
        onBlur={(event) => {
          onCommit(row, event.target.value);
        }}
        onKeyDown={(event) => {
          // Enter commits, so the keyboard path does not depend on moving focus away.
          if (event.key === "Enter") event.currentTarget.blur();
        }}
        className="min-h-11 rounded-sm border border-control bg-surface px-2 text-sm text-fg tabular-nums"
      />
      <RowAction
        label="Clear"
        ariaLabel={`Clear follow-up for ${named}`}
        title="Remove this application's follow-up date."
        busy={false}
        disabled={pinned == null}
        onClick={() => {
          onClear(row);
        }}
      />
    </span>
  );
}

/** The facts that set a row apart, or nothing: a pinned follow-up (which outranks "no update
 *  recorded", which the group heading already says) and a posting taken down. */
function RowFacts({ row }: { row: AppliedRow }) {
  const quietDays = row.quiet === true ? daysSince(row.last_activity_at) : null;
  return (
    <>
      {row.follow_up != null ? (
        <FollowUpBadge followUp={row.follow_up} />
      ) : row.quiet === true ? (
        <Badge
          label={
            quietDays == null ? "No update recorded" : `No update recorded · ${String(quietDays)} d`
          }
          reason="Still marked applied, with nothing logged on it — no status change, no note — for three weeks or more. That is the absence of a record, not evidence that the employer has not replied; a note or a status change clears it."
        />
      ) : null}
      <PostingStanding row={row} />
    </>
  );
}

/** One application as a single button: the whole row opens its record. */
function ApplicationItem({
  row,
  selected,
  onSelect,
}: {
  row: AppliedRow;
  selected: boolean;
  onSelect: (id: number) => void;
}) {
  const date = appliedLabel(row);
  return (
    <li>
      <button
        type="button"
        aria-current={selected ? "true" : undefined}
        onClick={() => {
          onSelect(row.application_id);
        }}
        className={`grid min-h-16 w-full grid-cols-[minmax(0,1fr)_auto] items-center gap-x-4 gap-y-1 border-l-4 px-6 py-3 text-left transition-colors duration-[120ms] ease-snap hover:bg-surface-2 ${
          selected ? "border-fg bg-surface-3" : "border-transparent"
        }`}
      >
        <span className="truncate text-base font-semibold text-fg">{text(row.title)}</span>
        <span className="text-xs whitespace-nowrap text-fg-3 tabular-nums">
          {date === EM_DASH ? "" : date}
        </span>
        <span className="truncate text-sm text-fg-2">
          <span>{text(row.company)}</span> · <span>{statusWords(row.status)}</span>
        </span>
        <span className="flex items-center justify-end gap-2 empty:hidden">
          <RowFacts row={row} />
        </span>
      </button>
    </li>
  );
}

/** The opened application: everything that can be changed or read about it. */
function RecordPanel({
  row,
  busy,
  historyOpen,
  headingRef,
  onToggleHistory,
  onStatus,
  onFollowUp,
  onClearFollowUp,
  onUnmark,
  onOpenPdf,
  onHistoryError,
  onNoted,
}: {
  row: AppliedRow;
  busy: boolean;
  historyOpen: boolean;
  headingRef: React.RefObject<HTMLHeadingElement | null>;
  onToggleHistory: (id: number) => void;
  onStatus: (row: AppliedRow, next: string, when: StatusWhen) => Promise<boolean>;
  onFollowUp: (row: AppliedRow, date: string) => void;
  onClearFollowUp: (row: AppliedRow) => void;
  onUnmark: (row: AppliedRow) => void;
  onOpenPdf: (postingId: number) => void;
  onHistoryError: (message: string) => void;
  onNoted: () => void;
}) {
  /* The absolute path behind the delivered PDF, which is what both the macOS and the Windows
     upload dialog accept pasted. `pathFromFileUri` guards `== null`, so a server that never
     learned to send `pdf_uri` costs the tooltip and nothing else. */
  const pdfPath = pathFromFileUri(row.pdf_uri ?? null);
  const postingId = row.posting_id ?? null;
  const named = `${text(row.company)} — ${text(row.title)}`;
  const historyId = `history-${String(row.application_id)}`;
  return (
    <section
      aria-label="Application record"
      className="flex min-w-0 flex-col gap-6 rounded-md border border-frame bg-surface p-6"
    >
      <div>
        <h2
          ref={headingRef}
          tabIndex={-1}
          className="text-lg font-semibold text-fg focus:outline-none"
        >
          <TitleCell row={row} />
        </h2>
        <p className="mt-1 text-sm text-fg-2">
          {text(row.company)} · {text(row.location)}
        </p>
      </div>
      <dl className="flex flex-wrap gap-x-8 gap-y-2 text-sm">
        <div>
          <dt className="text-xs text-fg-3">Applied</dt>
          <dd className="text-fg-2">{appliedLabel(row)}</dd>
        </div>
        <div>
          <dt className="text-xs text-fg-3">Recorded by</dt>
          <dd className="text-fg-2">{text(row.source)}</dd>
        </div>
      </dl>
      <StatusCell row={row} busy={busy} onChange={onStatus} />
      <FollowUpCell row={row} onCommit={onFollowUp} onClear={onClearFollowUp} />
      {/* T386. Only where a record exists: an absent one is not "nothing sent", and the History
          panel says which applications have none. */}
      {row.sent == null ? null : (
        <p className="max-w-[75ch] text-sm text-fg-2">{sentLine(row.sent)}</p>
      )}
      <span className="flex flex-wrap items-center gap-2">
        <button
          type="button"
          aria-expanded={historyOpen}
          aria-controls={historyOpen ? historyId : undefined}
          aria-label={`History of ${named}`}
          title="The application's ledger — every status it has held, and its notes — and a box to add a note."
          onClick={() => {
            onToggleHistory(row.application_id);
          }}
          className="inline-flex min-h-11 items-center rounded-sm border border-control px-3 text-sm text-fg-2 transition-colors duration-150 ease-in-out hover:border-fg-2 hover:text-fg"
        >
          History
        </button>
        {/* Offered exactly when `GET /api/pdf/<posting_id>` would serve it: the server probes the
            canonical artifact, and there is no posting id to ask with on a row the queue never
            delivered. */}
        {row.pdf_available === true && postingId != null ? (
          <RowAction
            label="Open PDF"
            title={
              pdfPath == null
                ? "Opens inline, in a new tab."
                : `Opens inline, in a new tab · ${pdfPath}`
            }
            busy={false}
            onClick={() => {
              onOpenPdf(postingId);
            }}
          />
        ) : null}
        {postingId == null ? (
          /* No posting id, so neither control has one to act on. Said in words rather than left
             as two missing buttons the reader cannot account for. */
          <span className="text-xs text-fg-3">
            never delivered — no résumé, nothing to undo here
          </span>
        ) : row.can_unmark === true ? (
          <RowAction
            label="Undo this record"
            title="Takes back a record made by mistake. The status becomes ‘withdrawn’ — exactly what choosing Withdrawn in the status menu does — the history keeps ‘applied, then withdrawn’, nothing is deleted, and the job returns to your list. Undoable from the toast."
            busy={busy}
            onClick={() => {
              onUnmark(row);
            }}
          />
        ) : (
          /* The write is per JOB — it withdraws the job's LATEST attempt — so on any other attempt
             the control would act on a row the reader did not click. The server's own answer
             decides (`can_unmark`), and `=== true` withholds it for a server that never learned to
             send the field. */
          <span className="max-w-[75ch] text-xs text-fg-3">
            no undo here — only a job&apos;s latest attempt, still recorded as submitted, can be
            taken back
          </span>
        )}
      </span>
      {historyOpen ? (
        <div id={historyId} className="flex flex-col gap-3">
          <SentRecord
            applicationId={row.application_id}
            revision={row.last_activity_at ?? null}
            onError={onHistoryError}
          />
          <ApplicationHistory
            applicationId={row.application_id}
            revision={row.last_activity_at ?? null}
            named={named}
            onNoted={onNoted}
            onError={onHistoryError}
          />
        </div>
      ) : null}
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
  /* The band's facet. Not stored in the URL or `sessionStorage`: the queue's facets are, and this
     page has no deep-link contract to keep — one piece of state, cleared by a reload. */
  const [facet, setFacet] = useState<AppliedFacet | null>(null);
  /* The application whose record is open on the right, and those whose ledger is open inside it. */
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const recordHeading = useRef<HTMLHeadingElement>(null);
  /* Set by a pick, so focus follows the reader into the record and not on a mere refetch. */
  const focusRecord = useRef(false);
  const [historyOpen, setHistoryOpen] = useState<ReadonlySet<number>>(new Set());
  const [quietOpen, setQuietOpen] = useState(false);

  const load = useCallback(
    () =>
      getApplied()
        .then((response) => {
          setRows(response.rows);
          setCounts(response.counts);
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
  useEffect(() => {
    if (focusRecord.current && selectedId !== null) {
      recordHeading.current?.focus();
      focusRecord.current = false;
    }
  }, [selectedId]);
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

  const toggleHistory = useCallback((applicationId: number) => {
    setHistoryOpen((current) => {
      const next = new Set(current);
      if (next.has(applicationId)) next.delete(applicationId);
      else next.add(applicationId);
      return next;
    });
  }, []);

  const onHistoryError = useCallback(
    (message: string) => {
      push({ message, tone: "error" });
    },
    [push],
  );

  const visible = useMemo(() => {
    const needle = query.trim();
    const matched = (rows ?? []).filter(
      (row) =>
        matchesAppliedQuery(row, needle.toLowerCase()) &&
        // `isFollowUpDue` is `<= today` on the BROWSER's calendar, which is the server's own: the
        // viewer only ever talks to loopback. It guards `== null`, so a row from a server that
        // omits the field is simply not due rather than a throw.
        (facet !== "due" || isFollowUpDue(row.follow_up)) &&
        (facet !== "quiet" || row.quiet === true),
    );
    return sortAppliedRows(matched, sort);
  }, [rows, query, sort, facet]);

  if (error !== null) {
    // Announced, not merely printed: this replaces the whole page with no other signal.
    return (
      <div role="alert" className="max-w-2xl rounded-md bg-surface-2 p-5">
        <h2 className="text-base text-fg">Your applied history could not be loaded.</h2>
        <p className="mt-1 text-sm text-fg-2">
          Nothing was changed. Trying again usually works; your jobs are unaffected.
        </p>
        <p className="mt-2 text-xs text-fg-3">{error}</p>
        <button
          type="button"
          onClick={retry}
          className="mt-4 inline-flex min-h-11 items-center gap-2 rounded-sm bg-primary px-4 text-sm font-semibold text-on-primary transition-colors duration-150 ease-in-out hover:bg-primary-strong"
        >
          Try again
        </button>
      </div>
    );
  }
  if (rows === null || counts === null) {
    return (
      <div aria-busy="true" className="flex flex-col gap-3">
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
              className="inline-flex min-h-11 items-center rounded-sm bg-surface-2 px-4 text-sm font-medium text-fg hover:bg-surface-3"
            >
              Try again
            </button>
            Your jobs are unaffected; the Jobs page works while this loads.
          </span>
        ) : null}
      </div>
    );
  }

  const facetActive = facet !== null || query.trim() !== "";
  const groups = groupApplied(visible);
  const selected = rows.find((row) => row.application_id === selectedId) ?? null;
  const select = (id: number) => {
    focusRecord.current = true;
    setSelectedId(id);
  };
  const openPdf_ = (postingId: number) => {
    void openPdf(postingId).catch((caught: unknown) => {
      push({
        message: caught instanceof Error ? caught.message : "Could not open the PDF.",
        tone: "error",
      });
    });
  };
  const onNoted = () => {
    void load();
  };
  const groupList = (key: "needs" | "waiting" | "quiet" | "ended") =>
    groups[key].map((row) => (
      <ApplicationItem
        key={row.application_id}
        row={row}
        selected={row.application_id === selectedId}
        onSelect={select}
      />
    ));
  const heading = "px-6 pt-6 pb-2 text-sm font-semibold text-fg";
  const count = "font-normal text-fg-3 tabular-nums";
  /* Quiet is closed until asked for, and opens by itself while a search or a filter is narrowing
     the list: a search that hides its own matches is a broken search. */
  const quietExpanded = quietOpen || facetActive;
  const sortValue = `${sort.key}:${sort.direction}`;

  return (
    <div className="flex flex-col gap-6">
      <h1 className="page-title">Applied</h1>

      <div className="grid items-start gap-6 min-[1400px]:grid-cols-[minmax(0,56rem)_minmax(0,1fr)]">
        <div className="flex min-w-0 flex-col gap-6">
          <section
            aria-label="Applied history status"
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
            <div className="flex flex-wrap gap-2">
              {/* Drawn only when the server sent the figure. `== null` and never `=== null`: a
                  server older than the field omits it, and the honest render for a count nobody
                  took is no cell — not a zero, which would claim a measurement. */}
              {counts.follow_up_due == null ? null : (
                <FacetChip
                  label="follow-up due"
                  value={counts.follow_up_due}
                  pressed={facet === "due"}
                  title="Applications whose pinned follow-up date has arrived — today or earlier, on this machine's calendar. Counted once per job, however many attempts it holds. Click to show only these."
                  onToggle={() => {
                    setFacet((current) => (current === "due" ? null : "due"));
                  }}
                />
              )}
              {counts.quiet == null ? null : (
                <FacetChip
                  label="no update recorded"
                  value={counts.quiet}
                  pressed={facet === "quiet"}
                  title="Still marked applied, with nothing logged — no status change, no note — for three weeks or more. That is the absence of a record, not evidence the employer has not replied. Click to show only these."
                  onToggle={() => {
                    setFacet((current) => (current === "quiet" ? null : "quiet"));
                  }}
                />
              )}
            </div>
            <label className="flex items-center gap-2 text-sm text-fg-2">
              Sort
              <select
                value={sortValue}
                onChange={(event) => {
                  const [key, direction] = event.target.value.split(":") as [
                    AppliedSortState["key"],
                    AppliedSortState["direction"],
                  ];
                  setSort({ key, direction });
                }}
                className="min-h-9 rounded-sm border border-control bg-surface px-2 text-sm text-fg"
              >
                <option value="date:desc">Newest first</option>
                <option value="date:asc">Oldest first</option>
                <option value="company:asc">Company A to Z</option>
                <option value="follow_up:asc">Follow-up soonest</option>
                <option value="posting_status:asc">Posting status</option>
              </select>
            </label>
            {/* The only cell that answers "did my search match anything", so it is announced: a
                count that changes silently is a change a screen-reader reader never learns about
                (SC 4.1.3). */}
            <div role="status" className="ml-auto text-sm text-fg-2 tabular-nums">
              Showing {visible.length.toLocaleString()} of {(counts.total ?? 0).toLocaleString()}
            </div>
          </section>

          {groups.needs.length === 0 ? null : (
            <section
              aria-label="Needs you now"
              className="rounded-md border-2 border-frame bg-surface-2 pb-3"
            >
              <h2 className={heading}>
                Needs you now <span className={count}>{groups.needs.length.toLocaleString()}</span>
              </h2>
              <ul>{groupList("needs")}</ul>
            </section>
          )}

          <section
            aria-label="Application history"
            className="rounded-md border border-frame bg-surface pb-3"
          >
            {visible.length > 0 ? null : (
              <p className="px-6 py-10 text-center text-sm text-fg-2">
                {/* The lever that would bring rows back, named for the filter that hid them. The
                    search box is tested first because it is the one the reader typed into; with
                    no text in it and rows on the wire, the facet is the only thing left that can
                    have emptied the list. */}
                {rows.length === 0 ? (
                  <>
                    Nothing applied yet — mark a lead applied from the queue, or run{" "}
                    <code className="font-mono text-[0.8125rem]">
                      boardwatch track add &lt;posting_id&gt;
                    </code>
                    .
                  </>
                ) : query.trim() !== "" ? (
                  "No application matches that search. Clear the text box to see them all."
                ) : facet === "quiet" ? (
                  "No application has gone three weeks without an update. Take the no update recorded cell again to see them all."
                ) : (
                  "No application's follow-up date has arrived. Take the follow-up due cell again to see them all."
                )}
              </p>
            )}
            {groups.waiting.length === 0 ? null : (
              <>
                <h2 className={heading}>
                  Waiting <span className={count}>{groups.waiting.length.toLocaleString()}</span>
                </h2>
                <ul>{groupList("waiting")}</ul>
              </>
            )}
            {groups.quiet.length === 0 ? null : (
              <>
                <h2 className={heading}>
                  <button
                    type="button"
                    aria-expanded={quietExpanded}
                    onClick={() => {
                      setQuietOpen((current) => !current);
                    }}
                    className="inline-flex min-h-9 items-center gap-3 rounded-sm font-semibold"
                  >
                    Quiet <span className={count}>{groups.quiet.length.toLocaleString()}</span>
                    <span aria-hidden="true" className="text-xs font-normal text-fg-3">
                      {quietExpanded ? "Hide" : "Show"}
                    </span>
                  </button>
                </h2>
                {quietExpanded ? <ul>{groupList("quiet")}</ul> : null}
              </>
            )}
            {groups.ended.length === 0 ? null : (
              <>
                <h2 className={heading}>
                  Ended <span className={count}>{groups.ended.length.toLocaleString()}</span>
                </h2>
                <ul>{groupList("ended")}</ul>
              </>
            )}
          </section>
        </div>

        {selected === null ? (
          <p className="rounded-md border border-frame bg-surface p-6 text-sm text-fg-3">
            Pick an application to see its record.
          </p>
        ) : (
          <RecordPanel
            row={selected}
            busy={busy.has(selected.application_id)}
            historyOpen={historyOpen.has(selected.application_id)}
            headingRef={recordHeading}
            onToggleHistory={toggleHistory}
            onStatus={onStatus}
            onFollowUp={writeFollowUp}
            onClearFollowUp={onClearFollowUp}
            onUnmark={onUnmark}
            onOpenPdf={openPdf_}
            onHistoryError={onHistoryError}
            onNoted={onNoted}
          />
        )}
      </div>

      <Drilldown title="Numbers" label="Numbers">
        <CountsCells counts={counts} />
        <ApplicationPace rows={rows} />
        <ApplyReadiness rows={rows} />
        <OutcomesPanel refresh={rows} />
        <LeadAging />
        <Withdrawals refresh={rows} />
        <PostingLifetime />
        <JdChanges refresh={rows} />
      </Drilldown>
    </div>
  );
}
