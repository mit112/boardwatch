/*
 * The only place the application talks HTTP. The token is attached here and nowhere else, and the
 * fixture switch lives here so no component knows whether the data came from the API or from
 * `src/fixtures/`.
 *
 * `?live=1` forces the real API, `?fixtures=1` forces the fixtures, and otherwise the build-time
 * `VITE_FIXTURES` decides — which `.env.development` sets, so `npm run dev` is demonstrable with
 * no server running while a production build always talks to the real one.
 *
 * PACKAGING TRAP — read before touching the fixture branches below.
 *
 * `src/fixtures/` must not reach the built bundle. It holds placeholder identity data, and the
 * repository's generalization gate scans every tracked file, so a fixture string compiled into
 * the committed bundle fails the gate and ships inside every wheel. `VITE_FIXTURES` alone cannot
 * prevent that: it only decides which branch RUNS, while a top-level `import` keeps the module in
 * the graph and Rollup emits it regardless. Every reference to `../fixtures/` must therefore be
 * a dynamic `import()` behind a literal `import.meta.env.DEV`, which Vite replaces with `false`
 * in a production build so the branch is provably dead and the module has no importer left.
 */
import { authHeaders, forgetToken } from "./token";
import type {
  Answers,
  ApplicationEventsResponse,
  ApplicationNoteResponse,
  ApplicationStatusResponse,
  AppliedHistoryResponse,
  AppliedResponse,
  BoardHealthResponse,
  BuildEconomics,
  DisputeResponse,
  RejectedResponse,
  BatchManualResponse,
  BatchSkipResponse,
  CompanionsResponse,
  FollowUpResponse,
  FormQuestionBank,
  JdChanges,
  VersionDiff,
  JudgeAgreement,
  NearMissesResponse,
  LeadAging,
  Outcomes,
  FastRejections,
  CompanyHiring,
  Gaps,
  PostingLifetime,
  StoreHygiene,
  QueueDetail,
  QueueResponse,
  ReportResponse,
  RevealResponse,
  RunFunnel,
  RunsResponse,
  RunStatusResponse,
  SourceYieldResponse,
  RunTrends,
  SentCheck,
  SkipResponse,
  VersionResponse,
  WaitingResponse,
  Withdrawal,
} from "./types";

function resolveFixtureMode(): boolean {
  // A production bundle holds no fixtures to serve, so no query parameter may claim otherwise.
  if (!import.meta.env.DEV) return false;
  const params = new URLSearchParams(window.location.search);
  if (params.get("live") === "1") return false;
  if (params.get("fixtures") === "1") return true;
  return import.meta.env.VITE_FIXTURES === "1";
}

export const FIXTURE_MODE = resolveFixtureMode();

export class ApiError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function request<T>(
  path: string,
  method: "GET" | "POST" = "GET",
  /* A JSON request body. Only the batch routes send one; `undefined` sends no body and no
     `Content-Type`, so every other call's request is byte-identical to what it always was. */
  body?: unknown,
): Promise<T> {
  if (import.meta.env.DEV && FIXTURE_MODE) {
    const { FixtureError, fixtureFetch } = await import("../fixtures/server");
    try {
      return (await fixtureFetch(path, method, body)) as T;
    } catch (error) {
      if (error instanceof FixtureError) throw new ApiError(error.status, error.message);
      throw error;
    }
  }
  const response = await fetch(path, {
    method,
    headers: {
      ...authHeaders(),
      Accept: "application/json",
      ...(body === undefined ? {} : { "Content-Type": "application/json" }),
    },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    // Loopback, same origin, no cookies: the bearer header is the only credential.
    credentials: "omit",
    mode: "same-origin",
    redirect: "error",
  });
  if (!response.ok) {
    // A 401 means the stored credential is stale (the server rotated its token). Drop it, or the
    // next reload replays the same rejected secret and the message below stops being actionable.
    if (response.status === 401) forgetToken();
    throw new ApiError(
      response.status,
      response.status === 401
        ? "Not authorised. Re-open the URL the CLI printed — it carries the token."
        : ((response.status === 400 ? await refusalReason(response) : null) ??
            `${String(response.status)} from ${path}`),
    );
  }
  return (await response.json()) as T;
}

/** A 400 is a refusal of what the person sent (a date in the future, say), and the server's
 *  `{"error": ...}` says what to change; any other failure keeps the status and path. */
async function refusalReason(response: Response): Promise<string | null> {
  try {
    const body: unknown = await response.json();
    if (typeof body === "object" && body !== null && "error" in body) {
      const reason = body.error;
      if (typeof reason === "string" && reason.trim() !== "") return reason;
    }
  } catch {
    // Not JSON: fall back to the status and path.
  }
  return null;
}

export const getQueue = (): Promise<QueueResponse> => request<QueueResponse>("/api/queue");

export const getDetail = (postingId: number): Promise<QueueDetail> =>
  request<QueueDetail>(`/api/queue/${String(postingId)}`);

export const markApplied = (postingId: number): Promise<AppliedResponse> =>
  request<AppliedResponse>(`/api/queue/${String(postingId)}/applied`, "POST");

/** The inverse of `markApplied`: the store's `mark_job_unapplied`, so the applied toast's undo is
 *  a real withdrawal rather than a local restore that leaves the application record standing. */
export const unapply = (postingId: number): Promise<AppliedResponse> =>
  request<AppliedResponse>(`/api/queue/${String(postingId)}/unapplied`, "POST");

/** The Undo of `unapply`: the same submission put back, its date kept (group D follow-up 12). */
export const reapply = (postingId: number): Promise<AppliedResponse> =>
  request<AppliedResponse>(`/api/queue/${String(postingId)}/reapplied`, "POST");

export const markSkipped = (postingId: number): Promise<SkipResponse> =>
  request<SkipResponse>(`/api/queue/${String(postingId)}/skipped`, "POST");

export const unskip = (postingId: number): Promise<SkipResponse> =>
  request<SkipResponse>(`/api/queue/${String(postingId)}/unskip`, "POST");

/**
 * A whole selection in ONE write, and `unskipMany` is its ONE-write undo.
 *
 * Keyed on `job_id` rather than `posting_id` because that is what skip state itself is keyed on
 * server-side: a skip survives its posting being revised, closed or regrouped. Every queue row
 * carries its `job_id`, so the caller never has to resolve one.
 */
export const skipMany = (jobIds: number[]): Promise<BatchSkipResponse> =>
  request<BatchSkipResponse>("/api/queue/skip", "POST", { job_ids: jobIds });

export const unskipMany = (jobIds: number[]): Promise<BatchSkipResponse> =>
  request<BatchSkipResponse>("/api/queue/unskip", "POST", { job_ids: jobIds });

/**
 * Move a lead to "Apply by hand", and back. Its own dimension, not a skip: a manual lead is a live
 * job the owner wants, so it stays listed under `manual` rather than draining away.
 */
export const markManual = (postingId: number): Promise<SkipResponse> =>
  request<SkipResponse>(`/api/queue/${String(postingId)}/manual`, "POST");

export const unmanual = (postingId: number): Promise<SkipResponse> =>
  request<SkipResponse>(`/api/queue/${String(postingId)}/unmanual`, "POST");

/** The batch pair, keyed on `job_id` exactly as `skipMany` is and for the same reason. */
export const manualMany = (jobIds: number[]): Promise<BatchManualResponse> =>
  request<BatchManualResponse>("/api/queue/manual", "POST", { job_ids: jobIds });

export const unmanualMany = (jobIds: number[]): Promise<BatchManualResponse> =>
  request<BatchManualResponse>("/api/queue/unmanual", "POST", { job_ids: jobIds });

export const report = (postingId: number): Promise<ReportResponse> =>
  request<ReportResponse>(`/api/queue/${String(postingId)}/reported`, "POST");

export const unreport = (postingId: number): Promise<ReportResponse> =>
  request<ReportResponse>(`/api/queue/${String(postingId)}/unreport`, "POST");

/**
 * Pin a follow-up date to a lead, and its inverse. `date` is `YYYY-MM-DD` and is validated
 * server-side; the input that produces it is a native `<input type="date">`, so the only way to
 * reach here with anything else is a stale bundle, which the 400 names.
 */
export const setFollowUp = (postingId: number, date: string): Promise<FollowUpResponse> =>
  request<FollowUpResponse>(`/api/queue/${String(postingId)}/followup`, "POST", { date });

export const clearFollowUp = (postingId: number): Promise<FollowUpResponse> =>
  request<FollowUpResponse>(`/api/queue/${String(postingId)}/unfollowup`, "POST");

// The same note keyed on a JOB, for the applied history. An imported application has no posting
// the queue delivered, so the two routes above cannot reach it — while the stored key is job-keyed
// either way (`queue.followup.<job_id>`), which is why both pairs write one piece of state.
export const setJobFollowUp = (jobId: number, date: string): Promise<FollowUpResponse> =>
  request<FollowUpResponse>(`/api/applied/${String(jobId)}/followup`, "POST", { date });

export const clearJobFollowUp = (jobId: number): Promise<FollowUpResponse> =>
  request<FollowUpResponse>(`/api/applied/${String(jobId)}/unfollowup`, "POST");

/*
 * One APPLICATION's lifecycle, keyed on `application_id` — the applied page's row key, and a
 * different id space from the posting ids above and the job ids of the follow-up pair, which is
 * why the server mounts these under their own `/api/applications/` prefix.
 */
export const setApplicationStatus = (
  applicationId: number,
  status: string,
  note?: string,
  when?: { occurred_at?: string; stage?: string },
  revert = false,
): Promise<ApplicationStatusResponse> =>
  request<ApplicationStatusResponse>(
    `/api/applications/${String(applicationId)}/status`,
    "POST",
    {
      status,
      ...(note === undefined ? {} : { note }),
      ...(when ?? {}),
      ...(revert ? { revert: true } : {}),
    },
  );

export const addApplicationNote = (
  applicationId: number,
  note: string,
): Promise<ApplicationNoteResponse> =>
  request<ApplicationNoteResponse>(`/api/applications/${String(applicationId)}/note`, "POST", {
    note,
  });

export const getApplicationEvents = (applicationId: number): Promise<ApplicationEventsResponse> =>
  request<ApplicationEventsResponse>(`/api/applications/${String(applicationId)}/events`);

export const getApplicationSent = (applicationId: number): Promise<SentCheck> =>
  request<SentCheck>(`/api/applications/${String(applicationId)}/sent`);

export const revealFolder = (postingId: number): Promise<RevealResponse> =>
  request<RevealResponse>(`/api/queue/${String(postingId)}/reveal`, "POST");

export const getApplied = (): Promise<AppliedHistoryResponse> =>
  request<AppliedHistoryResponse>("/api/applied");

export const getVersion = (): Promise<VersionResponse> => request<VersionResponse>("/api/version");

export const getRejected = (): Promise<RejectedResponse> =>
  request<RejectedResponse>("/api/rejected");

export const getWaiting = (): Promise<WaitingResponse> => request<WaitingResponse>("/api/waiting");

/** Record — or withdraw — the owner's disagreement with a lead's rejection. Moves nothing. */
/** "This is not above my level" (T430), and its undo. Answered by an older server with a 404. */
export const markNotSenior = (postingId: number): Promise<SkipResponse> =>
  request<SkipResponse>(`/api/queue/${String(postingId)}/not-senior`, "POST");
export const unmarkNotSenior = (postingId: number): Promise<SkipResponse> =>
  request<SkipResponse>(`/api/queue/${String(postingId)}/senior`, "POST");

export const disputeRejection = (postingId: number): Promise<DisputeResponse> =>
  request<DisputeResponse>(`/api/queue/${String(postingId)}/disputed`, "POST");

export const undisputeRejection = (postingId: number): Promise<DisputeResponse> =>
  request<DisputeResponse>(`/api/queue/${String(postingId)}/undispute`, "POST");

export const getAnswers = (): Promise<Answers> => request<Answers>("/api/answers");

export const getLeadAging = (): Promise<LeadAging> => request<LeadAging>("/api/lead-aging");

export const getOutcomes = (): Promise<Outcomes> => request<Outcomes>("/api/outcomes");

export const getFastRejections = (): Promise<FastRejections> =>
  request<FastRejections>("/api/fast-rejections");

export const getSourceYield = (): Promise<SourceYieldResponse> =>
  request<SourceYieldResponse>("/api/source-yield");

export const getJudgeAgreement = (): Promise<JudgeAgreement> =>
  request<JudgeAgreement>("/api/judge-agreement");

export const getNearMisses = (): Promise<NearMissesResponse> =>
  request<NearMissesResponse>("/api/near-misses");

export const getWithdrawals = (): Promise<{ withdrawals: Withdrawal[] }> =>
  request<{ withdrawals: Withdrawal[] }>("/api/withdrawals");

export const getFormQuestionBank = (): Promise<FormQuestionBank> =>
  request<FormQuestionBank>("/api/form-questions");

export const getPostingLifetime =(): Promise<PostingLifetime> =>
  request<PostingLifetime>("/api/posting-lifetime");

export const getStoreHygiene = (): Promise<StoreHygiene> =>
  request<StoreHygiene>("/api/store-hygiene");

export const getJdChanges = (): Promise<JdChanges> => request<JdChanges>("/api/jd-changes");

export const getVersionDiff = (postingId: number, from: number, to: number): Promise<VersionDiff> =>
  request<VersionDiff>(`/api/postings/${String(postingId)}/diff?from=${String(from)}&to=${String(to)}`);

export const getCompanyHiring = (): Promise<CompanyHiring> =>
  request<CompanyHiring>("/api/company-hiring");

export const getGaps = (days: number): Promise<Gaps> =>
  request<Gaps>(`/api/gaps?days=${String(days)}`);

export const getCompanions = (): Promise<CompanionsResponse> =>
  request<CompanionsResponse>("/api/companions");

export const getRuns = (): Promise<RunsResponse> => request<RunsResponse>("/api/runs");

export const getRunStatus = (): Promise<RunStatusResponse> =>
  request<RunStatusResponse>("/api/run-status");

export const getBoardHealth = (): Promise<BoardHealthResponse> =>
  request<BoardHealthResponse>("/api/board-health");

export const getRunTrends = (): Promise<RunTrends> => request<RunTrends>("/api/runs/trends");

export const getBuildEconomics = (): Promise<BuildEconomics> =>
  request<BuildEconomics>("/api/build-economics");

export const getFunnel =(runId: number): Promise<RunFunnel> =>
  request<RunFunnel>(`/api/runs/${String(runId)}`);

/**
 * The PDF endpoint needs the bearer header, so it cannot be a plain `window.open` on the URL —
 * that request would carry no `Authorization` and come back 401. The bytes are fetched, wrapped in
 * a blob URL and opened in a new tab, which is what "inline, new tab" means once the endpoint is
 * authenticated.
 */
export function openPdf(postingId: number): Promise<void> {
  return openPdfAt(`/api/pdf/${String(postingId)}`, "could not fetch the PDF");
}

/** T386. The `_applied/` copy, which the server sends only when its bytes are the ones recorded
 *  as sent; any other answer is an error here, never the current file in its place. */
export function openSentPdf(applicationId: number): Promise<void> {
  return openPdfAt(
    `/api/applications/${String(applicationId)}/sent/pdf`,
    "could not fetch the sent copy",
  );
}

async function openPdfAt(path: string, failure: string): Promise<void> {
  if (import.meta.env.DEV && FIXTURE_MODE) {
    throw new ApiError(501, "Fixture mode holds no PDF bytes. Run against the API to open it.");
  }
  const response = await fetch(path, {
    headers: authHeaders(),
    credentials: "omit",
    mode: "same-origin",
    redirect: "error",
  });
  if (!response.ok) {
    if (response.status === 401) forgetToken();
    throw new ApiError(response.status, failure);
  }
  const url = URL.createObjectURL(await response.blob());
  window.open(url, "_blank", "noopener,noreferrer");
  // The tab has the bytes by the time the task queue drains; holding the URL leaks it.
  window.setTimeout(() => {
    URL.revokeObjectURL(url);
  }, 60_000);
}
