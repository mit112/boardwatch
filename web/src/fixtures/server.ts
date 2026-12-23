/*
 * The fixture server. It answers exactly the paths in the HTTP contract, with the same shapes, so
 * the application code has no fixture-specific branches beyond the single switch in `api/client`.
 *
 * Three behaviours here exist to make failure paths demonstrable rather than theoretical:
 *   - a posting id divisible by 13 makes `applied` and `skipped` return HTTP 500, so the error
 *     toast and the row-restore path can be exercised deliberately;
 *   - up to four extra leads (ineligible ones are drained, not listed) arrive 30 seconds after load, so the quiet "N new — refresh" line
 *     appears without needing a real run to land;
 *   - `reveal` reports `ok: false` for one posting, which is what a platform with no file-manager
 *     handler looks like on the wire.
 */
import type {
  ApplicationEvent,
  AppliedHistoryResponse,
  RejectedResponse,
  AppliedRow,
  QueueCounts,
  QueueResponse,
  QueueRow,
  WaitingResponse,
} from "../api/types";
import { ANSWERS } from "./answers";
import { BOARD_HEALTH } from "./boardHealth";
import { LATE_ROWS, QUEUE_ROWS, byRank, detailFor } from "./data";
import { FUNNELS, RUNS, TRENDS } from "./runs";

const HOLD_MS = 30_000;
const LATENCY_MS = 140;

const ALL_ROWS = [...QUEUE_ROWS, ...LATE_ROWS].sort(byRank);

const bootedAt = Date.now();
const appliedJobIds = new Set<number>();
/*
 * Every job this session has marked applied, with its CURRENT status and its ledger. Kept apart
 * from `appliedJobIds`, which is "the queue hides this lead": a withdrawn application stays on the
 * applied page, exactly as the real `applied_rows` keeps it, while its lead goes back to the queue.
 */
const statusByJob = new Map<number, string>();
const eventsByJob = new Map<number, ApplicationEvent[]>();
let nextEventId = 1;

function logEvent(jobId: number, event: Omit<ApplicationEvent, "id" | "occurred_at" | "source">) {
  const ledger = eventsByJob.get(jobId) ?? [];
  ledger.push({ ...event, id: nextEventId++, occurred_at: new Date().toISOString(), source: "web" });
  eventsByJob.set(jobId, ledger);
}

/** The statuses that read as submitted, as the server's `APPLIED_STATUSES` holds them. */
const SUBMITTED = new Set(["applied", "interviewing", "offer", "rejected"]);

function moveStatus(jobId: number, to: string, note: string | null, stage: string | null = null): void {
  const from = statusByJob.get(jobId) ?? null;
  statusByJob.set(jobId, to);
  if (SUBMITTED.has(to)) appliedJobIds.add(jobId);
  else appliedJobIds.delete(jobId);
  logEvent(
    jobId,
    from === null
      ? { event_type: "created", from_status: null, to_status: to, note }
      : { event_type: "status_change", from_status: from, to_status: to, note, stage },
  );
}
const skippedPostingIds = new Set<number>();
const reportedPostingIds = new Set<number>();
const disputedJobIds = new Set<number>();
// Apply by hand, keyed on the JOB exactly as the server's `queue.manual.<job_id>` is.
const manualJobIds = new Set<number>();
/*
 * Follow-up dates, by posting. Seeded relative to TODAY rather than to a fixed date, so the
 * due marker and the "follow-up due" facet are demonstrable on any day the fixtures are opened —
 * a hard-coded 2026-09-20 stops being due the moment the calendar passes it.
 */
const followUpByPosting = new Map<number, string>();

function isoDaysFromToday(days: number): string {
  const when = new Date();
  when.setDate(when.getDate() + days);
  const month = String(when.getMonth() + 1).padStart(2, "0");
  const day = String(when.getDate()).padStart(2, "0");
  return `${String(when.getFullYear())}-${month}-${day}`;
}

/** The row as the API serves it: the follow-up is state this module holds, not a row field. */
function withFollowUp(row: QueueRow): QueueRow {
  return { ...row, follow_up: followUpByPosting.get(row.posting_id) ?? null };
}

// Two seeds, one arrived and one not, so both states are on the page before anything is clicked.
for (const [index, offset] of [
  [0, -2],
  [1, 9],
] as const) {
  const seeded = QUEUE_ROWS[index];
  if (seeded !== undefined) followUpByPosting.set(seeded.posting_id, isoDaysFromToday(offset));
}

function pool(): QueueRow[] {
  const released = Date.now() - bootedAt > HOLD_MS;
  return released ? ALL_ROWS : QUEUE_ROWS;
}

/**
 * Mirrors the server: an ineligible lead is drained, so it is never a row. Filtering it here is
 * what keeps the fixture band honest — the corpus generates ~65 ineligible leads, so listing them
 * while reporting a hardcoded count put the reconciliation `in_queue == eligible + uncertain` out
 * by ~65 on the one surface a reviewer actually looks at.
 */
function visibleRows(): QueueRow[] {
  return pool().filter(
    (row) =>
      row.verdict !== "ineligible" &&
      !appliedJobIds.has(row.job_id) &&
      !skippedPostingIds.has(row.posting_id) &&
      !reportedPostingIds.has(row.posting_id) &&
      !manualJobIds.has(row.job_id),
  );
}

/*
 * Apply by hand, mirroring the server's precedence: applied, skipped, reported and closed all
 * outrank it, and an `ineligible` verdict does not — the owner's choice to apply by hand stands.
 */
function manualRows(): QueueRow[] {
  return pool()
    .filter(
      (row) =>
        manualJobIds.has(row.job_id) &&
        row.status !== "closed" &&
        !appliedJobIds.has(row.job_id) &&
        !skippedPostingIds.has(row.posting_id) &&
        !reportedPostingIds.has(row.posting_id),
    )
    .map(withFollowUp);
}

/*
 * The D-332 lane split, mirroring the server: `rows` is the APPLY lane and `review` is a SECOND
 * LIST, not an exclusion. On the wire `review_reason` is non-null EXACTLY on a review-lane row, so
 * reading the field is not a fixture-local rule about lanes — it is the same single answer the
 * page renders, which is the property the real split has and a title-keyed guess did not.
 *
 * NEVER `row.off_target` here. That flag is `not_swe` alone, so it misses every lead held for a
 * location or for a role the gate merely could not call software — and it also FIRES on an
 * eligible off-target lead, which `lane()` promotes to the apply queue badge and all.
 */
function isReviewLane(row: QueueRow): boolean {
  return row.review_reason !== null;
}

function applyRows(): QueueRow[] {
  return visibleRows().filter((row) => !isReviewLane(row)).map(withFollowUp);
}

function reviewRows(): QueueRow[] {
  return visibleRows().filter(isReviewLane).map(withFollowUp);
}

const WAITING: WaitingResponse = {
  available: true,
  run_id: 5,
  rows: Array.from({ length: 60 }, (_, i) => ({
    posting_id: 900_000 + i,
    title: i % 2 === 0 ? "Software Engineer I" : "Backend Developer",
    company: `Example ${String(i + 1)}`,
    location: i % 5 === 0 ? null : "Austin, TX",
    found_days: 31 + i,
    posted_days: i % 3 === 0 ? null : 33 + i,
    apply_url: `https://example.com/jobs/${String(i)}`,
  })),
};

/** `GET /api/rejected`: the pool's ineligible, open leads not otherwise decided, gate-eligible
 *  first — the server's `rejected_payload`, over this module's state. */
function rejectedResponse(): RejectedResponse {
  const rows = pool()
    .filter(
      (row) =>
        row.verdict === "ineligible" &&
        row.status !== "closed" &&
        !appliedJobIds.has(row.job_id) &&
        !skippedPostingIds.has(row.posting_id) &&
        !reportedPostingIds.has(row.posting_id) &&
        !manualJobIds.has(row.job_id),
    )
    .sort((a, b) => Number(a.judge_verdict !== "eligible") - Number(b.judge_verdict !== "eligible"))
    .map((row) => ({
      posting_id: row.posting_id,
      job_id: row.job_id,
      title: row.title,
      company: row.company,
      provider: row.provider ?? null,
      location: row.location,
      remote_policy: row.remote_policy,
      posted_days: row.posted_days,
      first_seen: row.first_seen,
      apply_url: row.apply_url,
      delivered_run_id: row.delivered_run_id,
      judge_verdict: row.judge_verdict ?? null,
      pdf_available: row.pdf_available,
      disputed: disputedJobIds.has(row.job_id),
    }));
  return {
    rows,
    counts: {
      total: rows.length,
      gate_eligible: rows.filter((row) => row.judge_verdict === "eligible").length,
      disputed: rows.filter((row) => row.disputed).length,
    },
  };
}

/** The size of the rejected list, as the server's `_rejected` makes the cell and the list one set:
 *  a closed lead drains to `_closed`, so it is in neither. */
function ineligibleCount(): number {
  return rejectedResponse().counts.total;
}

function counts(rows: QueueRow[]): QueueCounts {
  const lastRun = RUNS[0];
  return {
    in_queue: rows.length,
    // Affirmatively eligible only. `uncertain` is counted separately and never added in.
    eligible: rows.filter((row) => row.verdict === "eligible").length,
    uncertain: rows.filter((row) => row.verdict === "uncertain").length,
    // The final gate's three, counted from the same `rows` and never folded into each other or
    // into the two above. `judge_unjudged` is `judge_verdict == null` exactly — the fixture pool
    // carries rows the gate has not spoken on, and they are not a clear.
    judge_eligible: rows.filter((row) => row.judge_verdict === "eligible").length,
    judge_uncertain: rows.filter((row) => row.judge_verdict === "uncertain").length,
    judge_unjudged: rows.filter((row) => row.judge_verdict == null).length,
    // Drained, not listed: `rows` never carries an ineligible lead, so this counts the pool.
    ineligible: ineligibleCount(),
    // Listed under `review`, not dropped — so unlike `ineligible` this counts a list the reader
    // can actually open. `in_queue` above is the apply lane alone, so the two together account
    // for every delivered lead.
    review: reviewRows().length,
    // Drained like `ineligible` and counted for the same reason, but counted over the whole pool
    // rather than the apply lane: a closed posting leaves the queue without any rule judging it.
    closed: pool().filter((row) => row.status === "closed").length,
    // The fixture pool models no cross-host pairs, so nothing here is ever a lane copy.
    lane_copy: 0,
    applied_ever: appliedJobIds.size,
    skipped: skippedPostingIds.size,
    reported: reportedPostingIds.size,
    manual: manualRows().length,
    // Over the apply lane, exactly as the server counts it: the cell is a facet, so its number
    // has to be the number of rows clicking it shows.
    follow_up_due: rows.filter(
      (row) => row.follow_up != null && row.follow_up <= isoDaysFromToday(0),
    ).length,
    delivered_last_run: rows.filter((row) => row.delivered_run_id === (lastRun?.id ?? -1)).length,
    last_run_finished: lastRun?.finished ?? null,
  };
}

/*
 * `GET /api/applied`, derived from the same `appliedJobIds` the mark route writes — so marking a
 * lead applied in the queue makes it appear here on the next load, which is the behaviour the page
 * exists for. The seeded set is empty, matching `data.ts`' own note that `applications` has never
 * held a row on the live store: an empty applied page is the honest starting state.
 *
 * `application_id` is synthesised from the job id (one attempt per job is all this fixture models)
 * and `posting_id` is the fixture row's own, because every fixture lead was delivered. The
 * `posting_id: null` case — an application whose job never reached the queue — has no fixture row
 * to hang off and is exercised in `web/src/__tests__/appliedPage.test.tsx` instead.
 */
function appliedResponse(): AppliedHistoryResponse {
  const rows: AppliedRow[] = [...statusByJob.keys()]
    .map((jobId) => ALL_ROWS.find((candidate) => candidate.job_id === jobId))
    .filter((row): row is QueueRow => row !== undefined)
    .map((row) => ({
      application_id: row.job_id,
      job_id: row.job_id,
      posting_id: row.posting_id,
      company: row.company,
      title: row.title,
      location: row.location,
      apply_url: row.apply_url,
      status: statusByJob.get(row.job_id) ?? "applied",
      submitted_at: new Date().toISOString(),
      created_at: new Date().toISOString(),
      posting_status: row.status,
      closed_at: row.status === "closed" ? row.first_seen : null,
      pdf_available: row.pdf_available,
      pdf_uri: row.pdf_uri,
      source: "web",
      provider: row.provider ?? null,
      // One attempt per job is all this fixture models, and it reads as applied, so it IS the
      // attempt the unapply route acts on. The earlier-attempt row — the one with no control —
      // has no fixture lead to hang off and is exercised in `appliedPage.test.tsx`.
      can_unmark: SUBMITTED.has(statusByJob.get(row.job_id) ?? ""),
      // From the SAME map the queue fixture serves, so `npm run dev` shows the two surfaces
      // agreeing about one lead: pin a date in the queue, mark it applied, and the date is here.
      follow_up: followUpByPosting.get(row.posting_id) ?? null,
      last_activity_at: eventsByJob.get(row.job_id)?.at(-1)?.occurred_at ?? null,
      // Nothing made this session is three weeks old, so the quiet badge is demonstrated in
      // `appliedPage.test.tsx` rather than here.
      quiet: false,
    }));
  const byStatus: Record<string, number> = {
    interested: 0,
    applied: 0,
    interviewing: 0,
    offer: 0,
    rejected: 0,
    withdrawn: 0,
  };
  for (const row of rows) byStatus[row.status] = (byStatus[row.status] ?? 0) + 1;
  return {
    rows,
    counts: {
      total: rows.length,
      // The whole catalog every time, zeros included, exactly as the server sends it.
      by_status: byStatus,
      posting_closed: rows.filter(
        (row) => SUBMITTED.has(row.status) && row.posting_status === "closed",
      ).length,
      // Per JOB, exactly as the server counts it — one attempt per job here, so the set is the
      // shape rather than the arithmetic — and `<=` today, so an overdue date is counted.
      follow_up_due: new Set(
        rows
          .filter(
            (row) =>
              SUBMITTED.has(row.status) &&
              row.follow_up != null &&
              row.follow_up <= isoDaysFromToday(0),
          )
          .map((row) => row.job_id),
      ).size,
      quiet: 0,
      submitted: rows.filter((row) => SUBMITTED.has(row.status)).length,
      responded: rows.filter((row) => ["interviewing", "offer", "rejected"].includes(row.status))
        .length,
    },
  };
}

export class FixtureError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function queueResponse(): QueueResponse {
  const rows = applyRows();
  // `counts` is computed over the APPLY lane, exactly as the server does: `in_queue`,
  // `eligible` and `uncertain` describe what is blindly appliable, and `review` is its own cell.
  // The fixture platform CAN reveal (one posting answers `ok: false`, which is a per-lead
  // failure rather than a missing handler), so the capability flag is true here.
  return {
    rows,
    review: reviewRows(),
    manual: manualRows(),
    counts: counts(rows),
    meta: { reveal_supported: true },
  };
}

function findRow(postingId: number): QueueRow {
  const row = ALL_ROWS.find((candidate) => candidate.posting_id === postingId);
  if (row === undefined) throw new FixtureError(404, `no posting ${String(postingId)}`);
  return row;
}

/**
 * The batch skip and its undo. Keyed on `job_id` on the wire, exactly as the real route is, and
 * translated to this module's posting-keyed bookkeeping here — a job id that no fixture row
 * carries is `failed`, which is how the "M failed" toast is demonstrable without a real server.
 */
function batchSkip(body: unknown, skip: boolean): unknown {
  const ids = (body as { job_ids?: unknown } | null)?.job_ids;
  if (!Array.isArray(ids) || ids.some((entry) => typeof entry !== "number")) {
    throw new FixtureError(400, 'expected {"job_ids": [<integer>, ...]}');
  }
  const skipped: number[] = [];
  const failed: number[] = [];
  for (const jobId of ids as number[]) {
    const row = ALL_ROWS.find((candidate) => candidate.job_id === jobId);
    if (row === undefined) {
      failed.push(jobId);
      continue;
    }
    if (skip) skippedPostingIds.add(row.posting_id);
    else skippedPostingIds.delete(row.posting_id);
    skipped.push(jobId);
  }
  return { skipped, failed };
}

/** The batch move to and from Apply by hand: `batchSkip`'s contract, answering under `manual`. */
function batchManual(body: unknown, on: boolean): unknown {
  const ids = (body as { job_ids?: unknown } | null)?.job_ids;
  if (!Array.isArray(ids) || ids.some((entry) => typeof entry !== "number")) {
    throw new FixtureError(400, 'expected {"job_ids": [<integer>, ...]}');
  }
  const manual: number[] = [];
  const failed: number[] = [];
  for (const jobId of ids as number[]) {
    if (!ALL_ROWS.some((candidate) => candidate.job_id === jobId)) {
      failed.push(jobId);
      continue;
    }
    if (on) manualJobIds.add(jobId);
    else manualJobIds.delete(jobId);
    manual.push(jobId);
  }
  return { manual, failed };
}

function route(method: string, path: string, body: unknown): unknown {
  if (method === "GET" && path === "/api/queue") return queueResponse();
  if (method === "POST" && path === "/api/queue/skip") return batchSkip(body, true);
  if (method === "POST" && path === "/api/queue/unskip") return batchSkip(body, false);
  if (method === "POST" && path === "/api/queue/manual") return batchManual(body, true);
  if (method === "POST" && path === "/api/queue/unmanual") return batchManual(body, false);
  if (method === "GET" && path === "/api/applied") return appliedResponse();
  if (method === "GET" && path === "/api/answers") return ANSWERS;
  // Dev serves no built bundle and its code is whatever Vite just reloaded: never stale.
  if (method === "GET" && path === "/api/version") return { bundle: null, code_changed: false };
  if (method === "GET" && path === "/api/rejected") return rejectedResponse();
  if (method === "GET" && path === "/api/waiting") return WAITING;
  if (method === "GET" && path === "/api/runs") return { runs: RUNS };
  if (method === "GET" && path === "/api/companions") return { companions: [] };
  if (method === "GET" && path === "/api/run-status") return { run_status: null };
  if (method === "GET" && path === "/api/near-misses")
    return {
      available: true,
      run_id: 1,
      profile: true,
      blocked: 0,
      one_unmet: 0,
      near_misses: 0,
      with_abstain: 0,
      gated_out: [],
      rules: [],
    };
  if (method === "GET" && path === "/api/withdrawals") return { withdrawals: [] };
  if (method === "GET" && path === "/api/source-yield") return { sources: {} };
  if (method === "GET" && path === "/api/build-economics")
    return {
      runs: [],
      not_rendered_leads: 0,
      applied_before_build_leads: 0,
      totals: { built: 0, applied: 0, closed: 0, skipped: 0, open: 0, apply_rate: null, settled_rate: null },
      boards: [],
    };
  if (method === "GET" && path === "/api/fast-rejections")
    return {
      window_hours: 48,
      wording: "possible unstated requirement",
      listed: 0,
      with_evaluation: 0,
      without_evaluation: 0,
      historical_evaluation: 0,
      families: [],
      rows: [],
    };
  if (method === "GET" && path === "/api/outcomes") {
    const none = { k: 0, n: 0, rate: null, ci: null };
    return {
      applications: 0,
      in_flight: 0,
      resolved: 0,
      no_snapshot: 0,
      withdrawn_left_out: 0,
      overall: { responded: none, interviewed: none, offer: none },
      days_to_answer: { median_days: null, n: 0, still_waiting: 0, catch_up_excluded: 0, timing_unknown: 0 },
      segments: {},
      headline: { top: null, bottom: null, verdict: "fewer than two score bands have resolved applications", text: "Not enough resolved applications in two score bands to compare." },
      rules: { no_response_after_days: 21, rate_floor: 10, compare_floor: 20, catch_up_days: 7, score_bands: ["0.0-0.2", "0.2-0.4", "0.4-0.6", "0.6-0.8", "0.8-1.0"] },
    };
  }
  if (method === "GET" && path === "/api/judge-agreement")
    return { lanes: {}, final_gate_splits: 0, split_rules: [], splits: [] };
  if (method === "GET" && path === "/api/lead-aging")
    return {
      leads: 0,
      still_waiting: 0,
      outcomes: {
        applied: { count: 0, median_days: null, p90_days: null },
        closed: { count: 0, median_days: null, p90_days: null },
        skipped: { count: 0, median_days: null, p90_days: null },
      },
      closed_before_applied_by_board: {},
    };
  if (method === "GET" && path === "/api/form-questions")
    return {
      forms: {
        stored: 3,
        eligible: 2,
        abstain: 1,
        ineligible: 0,
        unevaluated: 0,
        closed: 0,
        superseded: 0,
        no_questions: 0,
      },
      answers_readable: true,
      distinct: 2,
      unanswered: 1,
      standard_fields: ["first name", "last name", "email", "phone", "resume/cv", "cover letter"],
      questions: [
        { question: "What is your desired salary?", count: 2, answered: false },
        {
          question: "Are you legally authorized to work in the United States?",
          count: 2,
          answered: true,
        },
      ],
    };
  if (method === "GET" && path === "/api/store-hygiene")
    return {
      quarantine: {
        held: 0,
        drained: 0,
        oldest_held_days: null,
        last_drained_at: null,
        days_since_drain: null,
        stall_days: 14,
        stalled: false,
        weekly: [],
      },
      grouping: {
        merges: 0,
        merged_jobs: 0,
        without_source_job: 0,
        postings_approx: 0,
        per_1000_postings: null,
        methods: [],
        weekly: [],
      },
      store: {
        db_bytes: 0,
        wal_bytes: 0,
        total_bytes: 0,
        growth_recorded: false,
        series: [],
      },
      tables: { rows: [] },
    };
  if (method === "GET" && path === "/api/posting-lifetime")
    return {
      closed: { count: 0, median_days: null, p90_days: null },
      never_closed: 0,
      reopen: { events: 0, postings: 0, rate: null },
      to_apply: { count: 0, median_days: null, p90_days: null, excluded_imports: 0 },
      urgent: null,
      providers: [],
      companies: [],
    };
  if (method === "GET" && path === "/api/jd-changes")
    return {
      limit: 50,
      built: { checked: 0, stale: 0, rows: [] },
      applied: { checked: 0, changed: 0, excluded_imports: 0, no_posting_version: 0, rows: [] },
    };
  if (method === "GET" && path === "/api/company-hiring")
    return {
      window_days: 56,
      eligible_known: true,
      new: 0,
      eligible: 0,
      companies: 0,
      rows: [],
      watched_rows: [],
    };
  const gapsMatch = /^\/api\/gaps\?days=(\d+)$/.exec(path);
  if (method === "GET" && gapsMatch !== null)
    return {
      window_days: Number(gapsMatch[1]),
      since: "2026-08-01T00:00:00",
      lane: "all",
      problem: null,
      leads: 24,
      lanes: { apply: 16, review: 6, closed: 2 },
      measured: 21,
      no_requirements: 3,
      unmeasured: 0,
      have_terms: 5,
      terms: [
        { term: "Kubernetes", bucket: "gap", leads: 12, share: 12 / 21, lanes: ["apply", "review"],
          sources: { body: 12 }, examples: [61310] },
        { term: "Rust", bucket: "mentioned", leads: 4, share: 4 / 21, lanes: ["apply"],
          sources: { body: 4 }, examples: [] },
      ],
      postings: [
        { posting_id: 61310, title: "Platform Engineer", company: "Acme", url: "https://boards.test/61310" },
      ],
      comparison: {
        since: "2026-07-02T00:00:00", leads: 20, measured: 18, comparable: true,
        rising: [{ term: "Kubernetes", bucket: "gap", leads: 12, share: 12 / 21, previous_leads: 3,
                   previous_share: 3 / 18 }],
      },
    };
  if (method === "GET" && path === "/api/runs/trends") return TRENDS;
  if (method === "GET" && path === "/api/board-health") return BOARD_HEALTH;

  // T386. The fixture holds no PDF files, so it has no record to compare: every application
  // answers "not recorded", the shape an import has on the real server.
  const sentMatch = /^\/api\/applications\/(\d+)\/sent$/.exec(path);
  if (method === "GET" && sentMatch) {
    if (!statusByJob.has(Number(sentMatch[1]))) throw new FixtureError(404, "no such application");
    return { sent: null, posting_id: null, copy: null, current: null, jd_changed: null };
  }

  // The fixture's `application_id` IS the job id (one attempt per job), so the two maps above
  // answer for it directly.
  const appMatch = /^\/api\/applications\/(\d+)\/(events|status|note)$/.exec(path);
  if (appMatch) {
    const jobId = Number(appMatch[1]);
    const current = statusByJob.get(jobId);
    if (current === undefined) throw new FixtureError(404, "no such application");
    const sent = (body ?? {}) as { status?: unknown; note?: unknown; stage?: unknown };
    // The server's own note rules: text or absent, at most 2,000 characters once trimmed.
    if (sent.note != null && typeof sent.note !== "string") {
      throw new FixtureError(400, "a note must be text");
    }
    const note = typeof sent.note === "string" && sent.note.trim() !== "" ? sent.note.trim() : null;
    // Code points, as Python's `len()` counts them — not UTF-16 units.
    if (note !== null && [...note].length > 2000) {
      throw new FixtureError(400, "a note is at most 2000 characters");
    }
    if (method === "GET" && appMatch[2] === "events") return { events: eventsByJob.get(jobId) ?? [] };
    if (method === "POST" && appMatch[2] === "note") {
      if (note === null) throw new FixtureError(400, 'expected {"note": "<text>"}');
      logEvent(jobId, { event_type: "note", from_status: null, to_status: null, note });
      return { outcome: "noted", event_id: nextEventId - 1 };
    }
    if (method === "POST" && appMatch[2] === "status") {
      const to = sent.status;
      if (typeof to !== "string" || !["applied", ...SUBMITTED, "withdrawn"].includes(to)) {
        throw new FixtureError(400, "expected a status");
      }
      if (to === current) {
        if (note !== null) throw new FixtureError(409, `the application is already ${to}`);
        return { outcome: "unchanged", status: to, from_status: current };
      }
      moveStatus(jobId, to, note, typeof sent.stage === "string" ? sent.stage : null);
      return { outcome: "transitioned", status: to, from_status: current };
    }
  }

  const diffMatch = /^\/api\/postings\/(\d+)\/diff\?from=(\d+)&to=(\d+)$/.exec(path);
  if (method === "GET" && diffMatch) {
    return {
      posting_id: Number(diffMatch[1]),
      from: Number(diffMatch[2]),
      to: Number(diffMatch[3]),
      lines: [
        { kind: "hunk", text: "@@ -1,3 +1,3 @@" },
        { kind: "same", text: "Requirements" },
        { kind: "del", text: "3+ years of Python" },
        { kind: "add", text: "5+ years of Python" },
        { kind: "same", text: "Remote within the US" },
      ],
    };
  }

  const runMatch = /^\/api\/runs\/(\d+)$/.exec(path);
  if (method === "GET" && runMatch) {
    const funnel = FUNNELS[Number(runMatch[1])];
    if (funnel === undefined) throw new FixtureError(404, "no funnel artifact for that run");
    return funnel;
  }

  const detailMatch = /^\/api\/queue\/(\d+)$/.exec(path);
  if (method === "GET" && detailMatch) {
    return detailFor(withFollowUp(findRow(Number(detailMatch[1]))));
  }

  const actionMatch =
    /^\/api\/queue\/(\d+)\/(applied|unapplied|reapplied|skipped|unskip|reported|unreport|disputed|undispute|followup|unfollowup|manual|unmanual|reveal)$/.exec(
      path,
    );
  if (method === "POST" && actionMatch) {
    const row = findRow(Number(actionMatch[1]));
    const action = actionMatch[2];
    if (action === "reveal") {
      return row.posting_id === 40012
        ? { ok: false, reason: "no file-manager handler on this platform" }
        : { ok: true };
    }
    if (row.posting_id % 13 === 0) {
      throw new FixtureError(500, "fixture: this posting id always fails, on purpose");
    }
    if (action === "applied") {
      const already = appliedJobIds.has(row.job_id);
      if (!already) moveStatus(row.job_id, "applied", null);
      return { outcome: already ? "unchanged" : "created", job_id: row.job_id };
    }
    if (action === "unapplied") {
      // The applied toast's undo. Mirrors `mark_job_unapplied`: the record is withdrawn, so the
      // lead comes back into the pool rather than merely reappearing in this session's list.
      const known = appliedJobIds.has(row.job_id);
      if (known) moveStatus(row.job_id, "withdrawn", null);
      return { outcome: known ? "transitioned" : "unchanged", job_id: row.job_id };
    }
    if (action === "reapplied") {
      // The Undo of `unapplied`: the same submission put back, its date kept (group D 12).
      const back = !appliedJobIds.has(row.job_id);
      if (back) moveStatus(row.job_id, "applied", null);
      return { outcome: back ? "transitioned" : "unchanged", job_id: row.job_id };
    }
    if (action === "skipped") {
      skippedPostingIds.add(row.posting_id);
      return { outcome: "skipped" };
    }
    if (action === "unskip") {
      skippedPostingIds.delete(row.posting_id);
      return { outcome: "unskipped" };
    }
    if (action === "manual") {
      manualJobIds.add(row.job_id);
      return { outcome: "manual" };
    }
    if (action === "unmanual") {
      manualJobIds.delete(row.job_id);
      return { outcome: "unmanual" };
    }
    if (action === "disputed") {
      disputedJobIds.add(row.job_id);
      return { outcome: "disputed" };
    }
    if (action === "undispute") {
      disputedJobIds.delete(row.job_id);
      return { outcome: "undisputed" };
    }
    if (action === "reported") {
      reportedPostingIds.add(row.posting_id);
      return { outcome: "reported" };
    }
    if (action === "followup") {
      // The same strict parse the real route makes, so a bundle bug shows up here too rather
      // than only against a live server.
      const date = (body as { date?: unknown } | null)?.date;
      if (typeof date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(date)) {
        throw new FixtureError(400, 'expected {"date": "YYYY-MM-DD"}');
      }
      followUpByPosting.set(row.posting_id, date);
      return { outcome: "follow_up_set", follow_up: date };
    }
    if (action === "unfollowup") {
      followUpByPosting.delete(row.posting_id);
      return { outcome: "follow_up_cleared", follow_up: null };
    }
    reportedPostingIds.delete(row.posting_id);
    return { outcome: "unreported" };
  }

  throw new FixtureError(404, `${method} ${path} is not in the contract`);
}

export async function fixtureFetch(
  path: string,
  method: string,
  body?: unknown,
): Promise<unknown> {
  await new Promise((resolve) => window.setTimeout(resolve, LATENCY_MS));
  try {
    return route(method, path, body);
  } catch (error) {
    if (error instanceof FixtureError) throw error;
    throw new FixtureError(500, error instanceof Error ? error.message : "fixture failure");
  }
}
