/*
 * The HTTP contract, transcribed from the implementation plan's contract table. This file is the
 * single place the frontend's idea of a shape lives; if the server disagrees, this is the one file
 * to reconcile.
 *
 * Two shapes the contract table leaves open, resolved here and flagged so they are easy to find:
 *
 *  1. `score`, `coverage` and `off_target_reason` are NOT on the store-level `QueueRow` dataclass,
 *     but the queue row must show a score and a coverage figure and the minimum-score filter needs
 *     a number to compare. They are computed live (design §6.2: score via `rank/heuristic`,
 *     coverage via `tailor/coverage`, neither persisted), so they belong to the API layer beside
 *     the three derived booleans it already adds.
 *  2. `RequirementView` is named by the contract but not defined. It is modelled here as one row
 *     per recognised requirement, carrying both the coverage answer (`covered`) and the eligibility
 *     evidence for it (`rule`, `disposition`, `profile_field`, `quote`). Entries with a `rule` are
 *     rendered as evidence; all entries are rendered in the covered / missing lists.
 *
 * `rank` is deliberately absent: the contract says the rows arrive ranked, so rank is the position
 * in the array and is never a field that could disagree with the ordering it describes.
 */

/** The three verdicts arrive from the API verbatim and are never computed or inferred client-side. */
export type Verdict = "eligible" | "uncertain" | "ineligible";

/**
 * Three values, where `postings.status` holds two. `unverifiable` is derived server-side for an
 * open posting whose company nothing enumerates: no scan can ever mark it missing, so "still
 * open" was never measured (D-314/D-324). The frontend NEVER derives it — it has no idea which
 * boards are watched, and a second opinion about that would be a wrong one.
 */
export type PostingStatus = "open" | "closed" | "unverifiable";

/**
 * Which reason holds a lead in the review lane, from `delivery/review_gate.classify` —
 * the same call the lane itself is a projection of, so a row's reason and the list it arrived in
 * are one decision (D-332). A CLOSED set: the frontend's map over it is exhaustive, so adding a
 * member server-side is a compile error here rather than a row that silently renders bare.
 *
 * `role_vetoed` and `role_unconfirmed` are separate members and must stay separate. The role gate
 * returns three answers and only `not_swe` is a veto; `uncertain` is an abstain, and rendering it
 * as "not software" would assert the decision the gate declined to make.
 *
 * `eligibility_unconfirmed` and `experience_requirement` are separate for the same kind of reason.
 * The first says a BLOCKING rule (work authorization or clearance) abstained, so the JD has to be
 * read before anything is spent on the lead; the second says a stated experience bar is not
 * confirmed satisfied, which is a lead the reader may well still want. One member for both would
 * lose the distinction that decides what the reader does next.
 *
 * `no_requirements_found` and `unevaluated` are the two ABSENCES, and they are separate from each
 * other on the same test. The first says the catalog read the JD and found no requirement in it,
 * so nothing was cleared and the reader has to read it themselves — a state that will not change
 * until the catalog does. The second says nothing has evaluated the lead yet, which the next run
 * may well fix on its own. Both were the apply lane's largest population before A3 (521 and 34 of
 * 646 measured leads), so folding them would also lose the split that change is measured on.
 */
export type ReviewReason =
  | "ineligible_verdict"
  | "non_us_location"
  | "role_vetoed"
  | "role_unconfirmed"
  /*
   * The role gate's third non-pass answer (T184b): the user has no role taxonomy, so the gate
   * never read the title. Not a veto and not `role_unconfirmed` — nothing looked — and the
   * reader's next step is to give boardwatch a taxonomy, not to read the title.
   */
  | "role_gate_unmeasured"
  | "unevaluated"
  | "no_requirements_found"
  | "eligibility_unconfirmed"
  | "experience_requirement"
  | "seniority_above_band"
  | "seniority_judged_above_band"
  /*
   * The FINAL GATE's own `ineligible`, kept apart from `ineligible_verdict` above because the two
   * are different engines and the reader acts on them differently: that one is a versioned
   * deterministic rule firing against a resolved profile field, which is a catalog bug when it is
   * wrong; this is an independent read of the whole JD, which needs the quoted span opened and a
   * judgement made. It HOLDS the lead in review and never drains it — review is the fail-open
   * direction for a reading no rule produced.
   */
  | "judged_ineligible_verdict"
  /*
   * The only member that is a fact about the lead's HISTORY rather than about the posting as it
   * reads today: this job was BUILT, nothing has been applied to it, and the posting has since
   * been revised. A built decision governs its job permanently and the policy stamp hashes the
   * run manifest and not posting content, so nothing else notices — the lead sits in the apply
   * queue against a job description that has changed under the résumé tailored for it. Measured
   * live 2026-09-20: 34 of 887 built-but-unapplied jobs. It HOLDS and nothing is reopened.
   */
  | "revised_since_build"
  /*
   * The only member about OTHER jobs. This job's own text says how many of the employer's jobs one
   * person may apply to, and better leads or your applications use every place. The way out is to
   * choose between them, so the sentence travels with the row (`application_limit` below).
   */
  | "application_limit_reached"
  /* The job is years old and its employer has posted nothing on that board since. */
  | "dormant_board"
  /* An aggregator ad whose text was posted under five or more company names. */
  | "shared_ad"
  /*
   * The only member that does not come from the job description at all. The Greenhouse
   * APPLICATION FORM states a citizenship or export-control requirement the JD never mentions —
   * measured live on three apply-lane leads a hand pre-flight withdrew, none of which says
   * "citizen", "clearance", "ITAR" or "export" anywhere in its body. That is why the chip carries
   * the QUOTED question (`form_question` below): a reader sent to the JD for this reason finds
   * nothing there and concludes the gate misfired.
   */
  | "form_question_hard_stop"
  /*
   * The provider's own STRUCTURED `employmentType` says this is not a full-time engagement while
   * the job description says nothing a rule can quote. Measured live 2026-09-22 on the
   * 1,807-board fleet: the field is written by one provider only and reads non-full-time on 1,090
   * open postings; on 671 of those the engine sees no contract or internship prose at all, and 10
   * of those were reaching the blind-apply queue. It HOLDS and can never DECIDE — a
   * provider-authored field is not the frozen JD, so it cannot carry `ineligible`'s quoted span.
   */
  | "provider_employment_type";

/** One employer's H-1B filing history, counted over certified computing-role rows. */
export interface SponsorSeen {
  computing_rows: number;
  /** Of `computing_rows`, those at the DOL's lowest two wage levels (I and II). */
  computing_low_wage_rows: number;
  /** ISO date of the most recent decision counted, or `null`. */
  latest_decision: string | null;
}

export type Tier = "gold" | "silver" | "bronze" | "staffing";
/** Why a job is in its tier. Each reason belongs to one tier; `lib/tiers.ts` has the words. */
export type TierReason =
  | "new_grad_top"
  | "new_grad_top_older"
  | "new_grad_smaller"
  | "top_a_year"
  | "top_no_level"
  | "top_no_level_older"
  | "top_higher_level"
  | "new_grad_no_record"
  | "not_judged"
  | "in_doubt"
  | "own_ad_rejected"
  | "other"
  | "staffing";
export interface JobTier {
  tier: Tier;
  reason: TierReason;
}

export interface QueueRow {
  posting_id: number;
  job_id: number;
  title: string;
  company: string;
  /**
   * Discovery provenance from `companies.provider`. Application-site labels, grouping and filters
   * use `apply_url` instead: a job found on LinkedIn may open an employer's Workday form.
   * Optional because an older running server may omit this field.
   */
  provider?: string | null;
  /** The PRIMARY location: the first entry of `locations`, or `null` when the list is empty. */
  location: string | null;
  /**
   * Every location the posting lists, de-duplicated case-insensitively with the whitespace
   * trimmed, in the board's original order; `[]` when it names none. This is the same list the
   * store-level row carries, NOT a re-split of the joined `location` string above — a separator
   * that appears inside a location ("Washington, D.C.") makes the two answers differ, and only
   * one of them is what the board actually published.
   */
  locations: string[];
  remote_policy: string | null;
  /** From the nullable `postings.posted_at`. `null` renders as an em dash, NEVER as `0d`. */
  posted_days: number | null;
  /** When it was posted. Absent from a server older than the page. */
  posted_at?: string | null;
  first_seen: string;
  status: PostingStatus;
  verdict: Verdict | null;
  /**
   * The FINAL GATE's own verdict on this lead — a SECOND opinion beside `verdict`, never a
   * component of it. `verdict` is the deterministic rules engine's roll-up; this is an
   * independent read of the job description, and the whole value of showing both is that they
   * can disagree: on the measured apply lane 42 of 390 judged leads read `uncertain` here while
   * the rules engine had cleared them.
   *
   * `null` is "the gate has not spoken" — no gate row exists for this lead under the current
   * identity — and is never "the gate cleared it". The honest render for it is NOTHING: an
   * "unjudged" chip on every row would be a chip on every row of an older server's queue, which
   * says nothing about any lead.
   *
   * Optional on the wire for the same reason `judge_seniority_above_band` is: `boardwatch web`
   * serves the bundle from DISK while running the Python it imported at STARTUP, so a long-lived
   * viewer can serve a bundle newer than its own API. An older server omits the field, and
   * `undefined` must read the same as `null` — hence `== null` at every use, never `=== null`.
   */
  judge_verdict?: Verdict | null;
  /**
   * The largest whole years bar a required experience row asked for and the current evaluation
   * found unmet, or `null` when there is none. Optional because an older server omits it:
   * `undefined` reads the same as `null`, so guard with `== null`.
   */
  years_asked?: number | null;
  apply_url: string | null;
  delivered_run_id: number | null;
  tex_uri: string;
  pdf_uri: string | null;
  target_flag: boolean | null;

  /* Derived by the API, not the store. */
  thin_jd: boolean;
  off_target: boolean;
  pdf_available: boolean;

  /* Computed live by the API; labelled "as of now" wherever they are shown. */
  score: number | null;
  /** Résumé keyword coverage as a fraction 0..1. `null` exactly when `thin_jd` is true. */
  coverage: number | null;
  /**
   * The server's own explanation of the score — which components contributed and by how much.
   * `null` when the ranker recorded none. Rendered VERBATIM: the frontend never infers a reason
   * from the score, because a hand-written explanation is a second, wrong opinion about a shipped
   * ranker in exactly the way `off_target_reason` below is.
   */
  why: string | null;
  /**
   * Why the role gate vetoed the title, carrying the text it actually matched. Displayed beside
   * the badge so a veto is auditable. The frontend never re-derives this from the title: a
   * hand-written title pattern is a second, wrong opinion about a shipped gate.
   */
  off_target_reason: string | null;
  /**
   * Non-`null` EXACTLY on a review-lane row, so this and "the row arrived in `review`" are the
   * same statement. Never re-derive it from `off_target`: that flag is `not_swe` alone, while the
   * lane also holds a confirmed non-US location and a title the gate merely could not call
   * software, so most review leads carry a reason and no badge.
   */
  review_reason: ReviewReason | null;
  /**
   * How this job gets applied to, from its apply URL and the owner's `apply-routes.toml`. Optional
   * because a viewer older than the field omits it; read that as `hand`, the route with no promise.
   */
  apply_route?: ApplyRoute;
  /**
   * Why the route above is what it is, when the owner's config knows a reason — today only an
   * account wall ("needs an account on workday.com"). `null` or absent is "no reason known", which
   * is not the same as "auto": the route is the answer and this only explains it.
   */
  apply_route_reason?: string | null;
  /**
   * What the badge's tooltip needs when this employer has been seen filing H-1B applications for
   * computing roles in the owner's local index of public DOL filings. `null` or absent is "no
   * badge", and it means no record, a profile that does not need sponsorship, or no usable index.
   * It is never "does not sponsor": a record is evidence an employer filed, and no record is
   * evidence of nothing. Optional because a viewer older than the field omits it.
   */
  sponsor_seen?: SponsorSeen | null;
  /** Whether it is a staffing firm, by its visa filings or the owner's list. `null`: neither says. */
  staffing?: boolean | null;
  /**
   * How soon to apply. Only on a listed job the owner applies to by hand, for a profile that targets
   * entry-level jobs. Absent on every other row, on a detail, and from a server older than the tiers.
   */
  job_tier?: JobTier | null;
  /** The kinds of work the title names, in words. `[]`: it names none. Absent from an older server. */
  kinds?: string[];
  /** The pay range the job lists. `null`: none was found, which is not "unpaid". */
  pay?: Pay | null;
  /** The requirements the job's own page lists. `null`: nothing current has read the job. */
  checks?: CheckCounts | null;
  /**
   * The final gate's BODY-seniority reading: `true` exactly when the judge read the job
   * description as describing a role above the target band.
   *
   * On a REVIEW row the same reading already arrives as `review_reason:
   * "seniority_judged_above_band"`, so what this field is FOR is the apply-lane row — the case
   * that exists only while `gate.seniority_hold` is off, where D-504 records the reading but
   * does not act on it. The server has always sent this; nothing rendered it, so a recorded
   * reading was invisible on the page. A signal that cannot be seen is a monitoring failure,
   * not a conservatism feature.
   *
   * Optional on the wire for the same reason `locations` is: `boardwatch web` serves the bundle
   * from DISK while running the Python it imported at STARTUP, so a long-lived viewer can serve
   * a bundle newer than its own API. An older server omits the field, and the honest render for
   * "the server cannot say" is no badge.
   */
  judge_seniority_above_band?: boolean;
  /**
   * T430. The owner said this job is not above their level, so neither seniority reading holds it.
   * Optional because a viewer older than the field omits it, and then nothing was said.
   */
  marked_not_senior?: boolean;
  /**
   * The QUOTED question from the Greenhouse application form that holds this lead, or `null`.
   *
   * Optional on the wire for exactly the reason `judge_seniority_above_band` above is: `boardwatch
   * web` serves this bundle from DISK while running the Python it imported at STARTUP, so a
   * long-lived viewer can serve a bundle newer than its own API. An older server omits the key,
   * and `undefined` has to render as "no quote available" rather than throw.
   *
   * `null` on every lead the gate does not hold, INCLUDING a Greenhouse lead whose form was read
   * and matched nothing. An absent hold has no evidence, and an empty string here would make
   * "no hard stop" and "a hard stop we cannot quote" the same value.
   */
  form_question?: string | null;
  /**
   * How many of this employer's jobs one person may apply to, in the job's own words. Set on every
   * job that says so, held or not. Optional: an older server does not send it.
   */
  application_limit?: string | null;
  /**
   * T92. The provider's `employmentType` verbatim when it states a non-full-time engagement, for
   * the `provider_employment_type` chip's tooltip. Optional for the reason `form_question` above
   * is: an older server omits the key and `undefined` has to read as "no value available" rather
   * than throw. `null` on every lead the gate does not hold for this reason.
   */
  provider_employment_type?: string | null;
  /**
   * The date this lead is to be looked at again, `YYYY-MM-DD`, or `null` when none is pinned.
   *
   * A NOTE on a lead rather than a disposition: it changes no lane, no verdict and no
   * applied/skipped/reported state, and it deliberately survives the lead being marked applied —
   * an applied lead is exactly the one that gets followed up on.
   *
   * A plain date and never an instant, because that is what it means: the server writes and
   * compares it in ITS OWN local zone, so "today" is due from 00:00 local rather than from 19:00
   * the previous evening. The frontend compares against the BROWSER's local date for the same
   * reason, and the two agree on the machine this viewer actually runs on — loopback only.
   *
   * Optional on the wire for the same reason `provider` is: `boardwatch web` serves this bundle
   * from DISK while answering from the Python it imported at STARTUP, so an older server omits
   * the key and the read is `undefined`. Every guard on it is `== null`.
   */
  follow_up?: string | null;
  /**
   * T125. Postings at the SAME company with a byte-identical current body, on ANOTHER job the
   * owner already applied to — most recent application first. `[]` when there are none.
   *
   * Annotation only: a repost under a new id can be a new opening, so the lead stays listed and
   * ranked exactly as it would be without this. Optional on the wire for the reason `follow_up`
   * is — an older server omits the key — so every read is `?? []`.
   */
  applied_identical_jd?: AppliedIdenticalJd[];
  /**
   * T401. The OTHER jobs at this employer the owner applied to in the last 30 days, most recent
   * first; never this lead's own job, and never a job already named in `applied_identical_jd`.
   * `[]` when there are none. A note, never a hold: nothing reads it to hide or re-rank a lead.
   * Optional on the wire for the reason `follow_up` is, so every read is `?? []`.
   */
  company_recent_applications?: CompanyRecentApplication[];
  /**
   * T402. Facts about the posting's dates: whether the employer's date was reset after the first
   * sighting, how often it reopened, and when an earlier posting with its title on the same board
   * closed. Never a hold or a rank. Optional on the wire for the reason `follow_up` is.
   */
  freshness?: Freshness;
}

export interface Pay {
  low: number;
  high: number;
  period: string;
  /** The currency sign the job prints. Never converted. */
  sign: string;
}

export interface CheckCounts {
  met: number;
  /** Not met, or not known. */
  open: number;
}

export interface SponsorRecords {
  /** Why the visa records could not be read, for a profile that needs them, or `null`. */
  problem: string | null;
}

export interface Freshness {
  /**
   * Whole days boardwatch first saw the posting before the employer's date, when that date was
   * reset; `null` when it was not, or when the board's date is not a publish date.
   */
  employer_date_reset_days: number | null;
  /** How many times the posting closed and came back. */
  reopened: number;
  /** When the earlier posting with this title on this board closed (UTC offset), or `null`. */
  reposted_after_close: string | null;
}

/** One applied posting whose job description is byte-identical to the lead's. */
export interface AppliedIdenticalJd {
  posting_id: number;
  title: string;
  /** The applied posting's primary location, or `null` when it names none. */
  location: string | null;
  /** When the application was submitted, with an explicit UTC offset; `null` when never recorded. */
  applied_at: string | null;
}

export interface CompanyRecentApplication {
  job_id: number;
  /** The job's newest posting's title. */
  title: string;
  /** When the application was submitted, with an explicit UTC offset. */
  applied_at: string;
  /** The application's status: `applied`, `interviewing`, `offer` or `rejected`. */
  status: string;
}

export interface QueueCounts {
  in_queue: number;
  /** The affirmatively-eligible count and the headline yield. `uncertain` is NEVER summed in. */
  eligible: number;
  /** Its own visible bucket. "Not yet known" — not a warning, and not a step below eligible. */
  uncertain: number;
  /**
   * Delivered leads the gate now rejects. They are NOT in `rows` and NOT in `in_queue`: an
   * ineligible lead is not work, and its folder is drained to `_ineligible` on disk. Counted
   * rather than silently dropped, so `in_queue` has no unexplained remainder.
   */
  ineligible: number;
  /**
   * Delivered leads held for a LOOK rather than blindly appliable — a foreign or unknown-and-
   * unverified location, or a title the role gate will not positively call software. They ARE
   * listed, under `QueueResponse.review`, and their folders sit in `_review` (D-332). Its own
   * cell for the same reason `ineligible` has one: `in_queue` counts the apply lane, so without
   * this the difference between it and the delivered set is an unexplained remainder.
   */
  review: number;
  /**
   * The FINAL GATE's reading of the same apply lane `eligible` and `uncertain` count, in three
   * cells that are never folded into each other or into those two. `judge_unjudged` is
   * `judge_verdict == null` EXACTLY — "the gate has not spoken" — and is not a catch-all: a lead
   * the gate called `ineligible` is in none of the three, the way a lead with no rules verdict is
   * in neither `eligible` nor `uncertain`.
   */
  judge_eligible: number;
  judge_uncertain: number;
  judge_unjudged: number;
  /**
   * Delivered leads whose posting the employer has since taken down. They are NOT in `rows` and
   * NOT in `in_queue`: a closed posting is not work, and its folder is drained to `_closed`. Its
   * own cell rather than folded into `ineligible` — nothing judged it, so calling it a rejection
   * would assert a decision no rule made.
   */
  closed: number;
  /**
   * Delivered leads whose employer-board twin is standing (D-498 rule (a)). They are NOT in `rows`
   * or `review`: the twin is the one to apply through, and this lead's folder is drained to
   * `_lane_copy`. Counted so the band still reconciles with the delivered set.
   */
  lane_copy: number;
  applied_ever: number;
  skipped: number;
  /**
   * Leads the owner flagged as wrongly-called-eligible, held for investigation. Its own bucket,
   * never folded into `skipped`: a report is a distinct signal, not disinterest. Excluded from
   * `rows` like a skip, so it is counted here rather than left an unexplained remainder.
   */
  reported: number;
  /**
   * Leads the owner moved to "Apply by hand" — live jobs they will apply to themselves, usually
   * behind an employer account. Listed under `QueueResponse.manual`, NOT in `rows` or `review`.
   * Optional on the wire: a server older than the field omits it, and the honest render is `0`.
   */
  manual?: number;
  /**
   * Leads in the APPLY lane whose follow-up date has arrived (`<= today`, in the server's local
   * date). Counted over the lane rather than over every stored follow-up because the cell is a
   * FACET: the number on it has to be the number of rows clicking it shows.
   *
   * Optional on the wire, and typed that way on purpose: a server older than the field omits it,
   * and the honest render for a count nobody took is `0`, not `NaN`.
   */
  follow_up_due?: number;
  delivered_last_run: number;
  last_run_finished: string | null;
}

export type ApplyRoute = "auto" | "hand" | "unresolved";

export interface QueueResponse {
  /**
   * The APPLY lane: exactly what the top level of `~/boardwatch-queue` holds, and therefore a
   * blind-apply list. Never contains a review lead or an ineligible one.
   */
  rows: QueueRow[];
  /**
   * The REVIEW lane: exactly what `_review` holds. Listed, not hidden — a review lead is work to
   * look at, unlike an ineligible one, which is excluded and only counted.
   *
   * Do NOT try to re-derive this from `off_target`. That flag is `not_swe` ONLY and never
   * `uncertain`, so most review leads carry no flag at all; the lane is the server's answer and
   * the only one that matches the folder tree. Each row's `review_reason` says which reason held
   * it, and is the only field that does.
   */
  review: QueueRow[];
  /**
   * The "Apply by hand" list: leads the owner moved out of both lanes to apply to themselves.
   * Optional because a server older than the field omits it; read it as `?? []`.
   */
  manual?: QueueRow[];
  counts: QueueCounts;
  /**
   * What this SERVER can do, as distinct from what the data says. Optional because a viewer older
   * than the field omits it entirely, and the honest default for an unknown capability here is
   * "assume it works": hiding a control that would in fact have worked costs the reader the only
   * route to the folder.
   */
  meta?: { reveal_supported: boolean };
  /** Whether routing is set up here. `problem` names a config or ledger that could not be read. */
  apply_routes?: { configured: boolean; problem: string | null };
  sponsors?: SponsorRecords;
  /** `problem` names the owner's employer lists when they could not be read. */
  job_tiers?: { problem: string | null };
}

/**
 * One row of `GET /api/applied`: one application ATTEMPT, newest first.
 *
 * Every posting-derived field is nullable, and that is the shape of the data rather than
 * defensiveness. An application imported from another tool's history matched a posting the store
 * holds, but nothing ever tailored a résumé for it, so the delivery queue never offered it —
 * `posting_id` is `null` for exactly those rows. It is the id every existing control keys on
 * (`/api/pdf/<id>`, `/api/queue/<id>/unapplied`), so a row without one gets no PDF and no unmark
 * rather than a button pointed at a sibling posting the queue never delivered.
 *
 * `status` is typed `string`, not a closed union, deliberately: it is rendered VERBATIM and never
 * indexed into a map, so a member this bundle has never heard of reads as itself instead of
 * throwing. The catalogs that ARE unions here (`Verdict`, `ReviewReason`) are the ones a component
 * looks up, which is what makes a closed type worth its containment cost.
 */
export interface AppliedRow {
  /** The stable list key. `job_id` is not one — a job can carry several attempts. */
  application_id: number;
  job_id: number;
  posting_id: number | null;
  company: string | null;
  title: string | null;
  location: string | null;
  apply_url: string | null;
  status: string;
  /** When the application was MADE. `null` for an attempt that never reached `applied`. */
  submitted_at: string | null;
  /** When boardwatch LEARNED of it, which is a different quantity and never a substitute. */
  created_at: string | null;
  posting_status: PostingStatus | null;
  /** When the employer took the posting down. `null` on a posting that is not closed. */
  closed_at: string | null;
  /** True exactly when `GET /api/pdf/<posting_id>` would serve the bytes. */
  pdf_available: boolean;
  pdf_uri: string | null;
  /** `application_events.source` for the event that set the current status: "web", "import". */
  source: string | null;
  /**
   * How the posting was DISCOVERED: the company's provider ("greenhouse", "lever", "jobapps").
   * Not `source`, which is who recorded the application. Optional: an older server omits it.
   */
  provider?: string | null;
  /**
   * Whether `POST /api/queue/<posting_id>/unapplied` would act on THIS attempt.
   *
   * The route is per JOB — it withdraws the job's latest attempt — while this page is one row per
   * attempt, so the control is offered on the row the server names and nowhere else. Read as
   * `=== true`: an older server omits the key, and `undefined` must withhold the control rather
   * than offer one that acts on a different row.
   */
  can_unmark: boolean;
  /**
   * The follow-up date pinned to this lead, `YYYY-MM-DD`, or `null` where none is.
   *
   * Resolved on `job_id` — the store's key is `queue.followup.<job_id>` — so every attempt on one
   * job carries the same date, and setting it from any of their rows moves all of them.
   */
  follow_up: string | null;
  /** The newest ledger event of any type, notes included. Optional: an older server omits it. */
  last_activity_at?: string | null;
  /** Still `applied` with nothing logged for three weeks. The SERVER decides, so the row and the
   *  band's `quiet` count can never disagree. */
  quiet?: boolean;
  /**
   * T386. Three facts from the record T385 wrote when the attempt moved into applied, or `null`
   * when there is none: an import, a mark before T385, a failed snapshot. `null` (or absent, from
   * an older server) is "not recorded", never "nothing was sent".
   */
  sent?: SentSummary | null;
}

/** What the applied row names from the `sent` record. Each field is `null` when unknown. */
export interface SentSummary {
  pdf_sha256: string | null;
  persona: string | null;
  posting_version_id: number | null;
}

/**
 * `GET /api/applications/<id>/sent` (T386): the record, and whether the files still hold it.
 *
 * `copy` is the `_applied/` copy against the recorded hash: `not_filed` means the record names no
 * folder, `unverifiable` that the PDF could not be read when it was marked. `current` is the file
 * `/api/pdf/<posting_id>` serves now. Every field is `null` when `sent` is.
 */
export interface SentCheck {
  sent: SentRecordData | null;
  posting_id: number | null;
  copy: "match" | "altered" | "missing" | "not_filed" | "unverifiable" | null;
  current: "same" | "differs" | "missing" | "unverifiable" | null;
  jd_changed: boolean | null;
}

/** The parts of T385's `sent` object this page reads. The server sends the whole closed set. */
export interface SentRecordData {
  pdf_sha256: string | null;
  pdf_missing_reason: string | null;
  persona: string | null;
  posting_version_id: number | null;
  queue_folder: string | null;
}

/**
 * The applied page's band. `by_status` carries EVERY member of the store's application-status
 * catalog on every response, zeros included, so a 0 is a measurement rather than a key the reader
 * has to guess was absent.
 *
 * `posting_closed` is applied-and-since-closed: it counts only the attempts that are still in a
 * submitted state, so a withdrawn attempt against a dead requisition is not reported as an
 * application waiting on an employer.
 */
export interface AppliedCounts {
  total: number;
  by_status: Record<string, number>;
  posting_closed: number;
  /** Applications whose pinned date has arrived, counted once per JOB however many attempts it
   *  holds, and gated on the submitted statuses exactly as `posting_closed` is. */
  follow_up_due: number;
  /** Rows whose `quiet` is true. Optional, like every field added after the first release. */
  quiet?: number;
  /** The response rate's denominator: attempts in a submitted status. */
  submitted?: number;
  /** Its numerator: attempts an employer answered — interviewing, offer or rejected. */
  responded?: number;
}

/** One `application_events` row. `event_type` is `created`, `status_change` or `note`, rendered
 *  verbatim for the reason `AppliedRow.status` is a plain string. */
export interface ApplicationEvent {
  id: number;
  event_type: string;
  from_status: string | null;
  to_status: string | null;
  occurred_at: string | null;
  source: string;
  note: string | null;
  /** The interview stage a move into `interviewing` named (T397); null on every other event. */
  stage?: string | null;
}

/** `GET /api/applications/<id>/events`, oldest first. */
export interface ApplicationEventsResponse {
  events: ApplicationEvent[];
}

/** `POST /api/applications/<id>/status`. `unchanged` means nothing was written. */
export interface ApplicationStatusResponse {
  outcome: "transitioned" | "unchanged";
  status: string;
  from_status: string | null;
}

/** `POST /api/applications/<id>/note`. */
export interface ApplicationNoteResponse {
  outcome: "noted";
  event_id: number;
}

/** `GET /api/version`: what the page needs to say the viewer is stale. */
export interface VersionResponse {
  /** The bundle entry script on DISK, e.g. `index-BR0ghf3X.js`, or null with no bundle. */
  bundle: string | null;
  /** The package's Python changed on disk since this viewer process started. */
  code_changed: boolean;
  /** The store's schema is older than this viewer's code, so its reads answer 503. Absent from a
   *  server that predates the field. */
  store_needs_migration?: boolean;
}

/**
 * One lead the rules rejected — `GET /api/rejected`. The queue only COUNTS these (its `ineligible`
 * cell); this is the list behind that number, so a false reject can be found. The rejection itself
 * is read from the lead's detail (`GET /api/queue/<id>`), whose requirement rows quote the span.
 */
export interface RejectedRow {
  posting_id: number;
  job_id: number;
  title: string;
  company: string;
  provider?: string | null;
  location: string | null;
  remote_policy: string | null;
  posted_days: number | null;
  first_seen: string | null;
  apply_url: string | null;
  delivered_run_id: number | null;
  /** The final gate's reading. `eligible` here, beside the rules' `ineligible`, is the
   *  disagreement that most often marks a false reject. */
  judge_verdict?: Verdict | null;
  pdf_available: boolean;
  /** The owner has disputed this rejection. It changes no verdict and no lane. */
  disputed: boolean;
}

export interface RejectedResponse {
  rows: RejectedRow[];
  counts: { total: number; gate_eligible: number; disputed: number };
}

/** One older job a judge cleared that no run has delivered: `GET /api/waiting`. */
export interface WaitingRow {
  posting_id: number;
  title: string;
  company: string;
  location: string | null;
  found_days: number;
  posted_days: number | null;
  apply_url: string | null;
}

export interface WaitingResponse {
  /** False before the first run that stored a list, which is not an empty list. */
  available: boolean;
  run_id: number | null;
  rows: WaitingRow[];
}

/** `POST /api/queue/<id>/disputed` and its inverse. */
export interface DisputeResponse {
  outcome: "disputed" | "undisputed";
}

/** `GET /api/applied`. Named for the history, not for the mark: `AppliedResponse` above is the
 *  POST route's answer and the two are different shapes. */
export interface AppliedHistoryResponse {
  rows: AppliedRow[];
  counts: AppliedCounts;
}

export interface RequirementView {
  requirement: string;
  covered: boolean;
  rule: string | null;
  disposition: string | null;
  profile_field: string | null;
  /** A span quoted out of the FROZEN posting version. Rendered as text, never as markup. */
  quote: string | null;
  /** Where the quote starts in the body the rules read, in characters (not UTF-16 units). Says which
   *  of two identical phrases was read. An older server omits it. */
  quote_start?: number | null;
  rationale: string | null;
}

export interface QueueDetail {
  row: QueueRow;
  /** `null` means no current posting version. Never `""` for that case. */
  jd_body: string | null;
  requirements: RequirementView[];
  board_target: string | null;
}

export type MarkOutcome =
  | "created"
  | "transitioned"
  | "unchanged"
  | "no_posting"
  | "no_job"
  | "skipped"
  | "unskipped"
  | "reported"
  | "unreported"
  | "manual"
  | "unmanual"
  | "not_senior"
  | "senior"
  | "follow_up_set"
  | "follow_up_cleared";

export interface AppliedResponse {
  outcome: MarkOutcome;
  job_id: number | null;
}

export interface SkipResponse {
  outcome: MarkOutcome;
}

/**
 * `POST /api/queue/skip` and `POST /api/queue/unskip`, which take `{ job_ids: [...] }` and act on
 * the whole list in one transaction.
 *
 * `skipped` names the ids the call acted on and `failed` the ids that named no standing lead —
 * reported rather than refused, so one stale id cannot discard the owner's decision about the
 * rest of a selection. Both are OPTIONAL on the wire for the same reason `locations` is: the
 * viewer serves this bundle from disk and answers from the Python it imported at start-up, so a
 * server that has the route but not a field must degrade to "nothing here" rather than throw.
 */
export interface BatchSkipResponse {
  skipped?: number[];
  failed?: number[];
  /** Ids that were already so before the call. An undo leaves them alone. */
  already?: number[];
}

/**
 * `POST /api/queue/manual` and `POST /api/queue/unmanual`: the same one-transaction batch as skip,
 * with `manual` naming the ids the call acted on in BOTH directions, as `skipped` does.
 */
export interface BatchManualResponse {
  manual?: number[];
  failed?: number[];
  already?: number[];
}

export interface ReportResponse {
  outcome: MarkOutcome;
}

/**
 * `POST /api/queue/{id}/followup` and `/unfollowup`. `follow_up` is the date the STORE now holds,
 * echoed back rather than assumed, so an optimistic row is reconciled against what was written.
 */
export interface FollowUpResponse {
  outcome: MarkOutcome;
  follow_up: string | null;
}

export interface RevealResponse {
  ok: boolean;
  reason?: string;
}

export interface AnswerQuestion {
  q: string;
  a: string;
  /** Shown, and NEVER copied. Some notes are warnings against reusing the answer as written. */
  note?: string | null;
}

export interface Answers {
  identity: Record<string, string | null>;
  work_auth: Record<string, string | null>;
  education: Record<string, string | null>[];
  questions: AnswerQuestion[];
}

export interface RunSummary {
  id: number;
  kind?: "delivery" | "scan" | "maintenance" | "unknown";
  incremental?: boolean;
  started: string | null;
  finished: string | null;
  status: string | null;
  boards_attempted: number | null;
  boards_complete: number | null;
  boards_partial: number | null;
  boards_unchanged: number | null;
  boards_failed: number | null;
  /** T340: boards read only to their newest-first head. `undefined` from an older server. */
  boards_head?: number | null;
  postings_seen: number | null;
  new_count: number | null;
  leads: number | null;
}

/* A companion status document (T294, `docs/companions.md`), served as validated. */
export interface CompanionItem {
  label: string;
  reason?: string;
  link?: string;
  needs_owner?: boolean;
}

export interface Companion {
  schema: string;
  name: string;
  /** `null` only on the stand-in for an unreadable document. */
  updated_at: string | null;
  state: "ok" | "running" | "failed" | "stale";
  summary: string;
  counts: Record<string, number>;
  items: CompanionItem[];
  /** Newest first; one row per night (T295). Absent on a companion that keeps none. */
  history?: { label: string; counts: Record<string, number> }[];
}

export interface CompanionsResponse {
  companions: Companion[];
}

/* `GET /api/run-status` (T287): the file the running pipeline rewrites at each stage boundary and
 * progress line. `alive` is the server's check that a `running` run's process still exists. */
export interface RunStatusStage {
  name: string;
  seconds: number;
}

export interface RunStatusActive {
  stage: string;
  done: number;
  total: number;
  elapsed_seconds: number;
  remaining_seconds: number | null;
  item: string | null;
}

export interface RunStatusDoc {
  run_id: number | null;
  state: "running" | "ok" | "failed";
  alive: boolean;
  started_at: string;
  updated_at: string | null;
  ended_at: string | null;
  fatal: string | null;
  stages: RunStatusStage[];
  active: RunStatusActive[];
  write_failures: number;
}

export interface RunStatusResponse {
  /** `null` when no run has written one; `{unreadable}` when the file could not be read. */
  run_status: RunStatusDoc | { unreadable: string } | null;
}

/* `GET /api/lead-aging` (T298). Days are from a lead's FIRST delivery to its first outcome. */
export interface AgingSummary {
  count: number;
  median_days: number | null;
  p90_days: number | null;
}

export interface LeadAging {
  leads: number;
  still_waiting: number;
  /** Applied, but only an import's date is known, so no wait is measured. Absent on older servers. */
  applied_date_unknown?: number;
  outcomes: { applied: AgingSummary; closed: AgingSummary; skipped: AgingSummary };
  /** Discovery provider -> delivered leads whose posting closed before any application. */
  closed_before_applied_by_board: Record<string, number>;
}

/* `GET /api/outcomes` (T398): whether the score predicts employer answers. `rate` and `ci` are
 * null below the rate floor; `ci` is the Wilson 95% interval. */
export interface OutcomeRate {
  k: number;
  n: number;
  rate: number | null;
  ci: [number, number] | null;
}

export interface OutcomeSegmentRow {
  segment: string;
  applications: number;
  in_flight: number;
  resolved: number;
  responded: OutcomeRate;
  interviewed: OutcomeRate;
  offer: OutcomeRate;
}

/* `GET /api/fast-rejections` (T400): rejections within `window_hours` of submitting, with the
 * rules of each posting's eligibility chain that abstained. A possible unstated requirement,
 * never a verdict: an `unmet` rule is never listed. */
export interface FastRejectionAbstain {
  rule_id: string;
  family: string;
  requiredness: string;
  /** The profile field the rule lacked, from `missing_profile_field:<field>`; null otherwise. */
  missing_fact: string | null;
  reason: string | null;
}

export interface FastRejectionRow {
  application_id: number;
  posting_id: number | null;
  title: string | null;
  company: string | null;
  hours_to_rejection: number;
  /** "current", "historical", or null when no evaluation is stored for the posting. */
  evaluation: "current" | "historical" | null;
  abstains: FastRejectionAbstain[];
}

export interface FastRejections {
  window_hours: number;
  wording: string;
  listed: number;
  with_evaluation: number;
  without_evaluation: number;
  /** Of `with_evaluation`, how many are historical (an earlier profile or rules catalog). */
  historical_evaluation: number;
  families: { family: string; rejections: number }[];
  rows: FastRejectionRow[];
}

export interface Outcomes {
  applications: number;
  in_flight: number;
  resolved: number;
  no_snapshot: number;
  withdrawn_left_out: number;
  overall: { responded: OutcomeRate; interviewed: OutcomeRate; offer: OutcomeRate };
  days_to_answer: {
    median_days: number | null;
    n: number;
    still_waiting: number;
    catch_up_excluded: number;
    timing_unknown: number;
  };
  /** Dimension name ("score band", "lane", ...) -> one row per segment, in the server's order. */
  segments: Record<string, OutcomeSegmentRow[]>;
  headline: { top: string | null; bottom: string | null; verdict: string; text: string };
  rules: {
    no_response_after_days: number;
    rate_floor: number;
    compare_floor: number;
    catch_up_days: number;
    score_bands: string[];
  };
}

/*
 * `GET /api/posting-lifetime` (T307). Lifetime is first seen to the posting's first close. A posting
 * that never closed is `never_closed` (a reopened, currently open posting is NOT one: it is in the
 * closed cohort at its first close) and is in no median. `count` on a lifetime row is CLOSED postings.
 */
export interface LifetimeSummary {
  count: number;
  median_days: number | null;
  p90_days: number | null;
}

export interface PostingLifetimeProvider extends LifetimeSummary {
  provider: string;
  never_closed: number;
  /** Postings that reopened after closing, over postings that closed. `null`: none closed. */
  reopen_rate: number | null;
  /** First seen to the earliest submitted application, for this provider's applied jobs. */
  to_apply: LifetimeSummary;
  /** `true`: postings close faster than we apply. `null`: either side is unmeasured. */
  urgent: boolean | null;
}

export interface PostingLifetimeCompany extends LifetimeSummary {
  company: string;
  provider: string;
  never_closed: number;
}

export interface PostingLifetime {
  closed: LifetimeSummary;
  never_closed: number;
  reopen: { events: number; postings: number; rate: number | null };
  /** `excluded_imports`: applied jobs left out because `track import` stamped the import time. */
  to_apply: LifetimeSummary & { excluded_imports: number };
  urgent: boolean | null;
  providers: PostingLifetimeProvider[];
  /** At least five closed postings each, most closed first, capped. */
  companies: PostingLifetimeCompany[];
}

/* `GET /api/store-hygiene` (T313). */
export interface StoreHygiene {
  quarantine: {
    held: number;
    drained: number;
    /** Days the longest-held body has waited. `null`: nothing is held. */
    oldest_held_days: number | null;
    last_drained_at: string | null;
    days_since_drain: number | null;
    stall_days: number;
    /** Something is held and nothing has drained inside `stall_days`. */
    stalled: boolean;
    /** Last eight weeks, oldest first; `drained` is by `reopened_at` (the drain stamps no run). */
    weekly: { week_start: string; quarantined: number; drained: number }[];
  };
  grouping: {
    merges: number;
    merged_jobs: number;
    without_source_job: number;
    /** Highest postings rowid: approximate. */
    postings_approx: number;
    per_1000_postings: number | null;
    methods: { method: string; algorithm_version: string | null; count: number }[];
    weekly: { week_start: string; merges: number }[];
  };
  store: {
    db_bytes: number;
    wal_bytes: number;
    total_bytes: number;
    /** `true` once a run shown in `series` has a recorded db size (T317). */
    growth_recorded: boolean;
    /** The last nightly runs, oldest first. `null` is not recorded (a run before T317, or an
     * unreadable file), never 0; `growth_bytes` is the db file's change since the run before. */
    series: {
      run_id: number;
      finished: string | null;
      db_bytes: number | null;
      wal_bytes: number | null;
      growth_bytes: number | null;
    }[];
  };
  /** `exact`: `COUNT(*)`; otherwise the highest rowid, an upper bound on the rows. */
  tables: { rows: { name: string; rows: number; exact: boolean }[] };
}

/* `GET /api/jd-changes` (T309): postings whose JD changed after a résumé was built or after an
 * application was sent. The two lists are never merged. Each row carries the board's posting URL
 * and both version ids; `GET /api/postings/<id>/diff` compares them (T316). */
export interface JdChangeRow {
  posting_id: number;
  job_id: number | null;
  title: string;
  company: string;
  url: string | null;
  /** Revised versions captured after the build / the submission. */
  revisions: number;
  latest_version_id: number;
  latest_revised_at: string;
}

export interface JdChangeBuilt extends JdChangeRow {
  built_at: string;
  built_version_id: number;
}

export interface JdChangeApplied extends JdChangeRow {
  application_id: number;
  status: string;
  submitted_at: string;
  /** The version live when the application was sent; null when none was captured by then. */
  sent_version_id: number | null;
}

/* `GET /api/postings/<posting_id>/diff?from=<version>&to=<version>` (T316): a line diff of two
 * versions' text. `hunk` is the `@@` marker opening a run of changes with a little unchanged context;
 * no lines at all means the two texts are the same. */
export interface VersionDiffLine {
  kind: "add" | "del" | "same" | "hunk";
  text: string;
}

export interface VersionDiff {
  posting_id: number;
  from: number;
  to: number;
  lines: VersionDiffLine[];
}

export interface JdChanges {
  /** The most rows each list carries; the counts cover them all. */
  limit: number;
  built: { checked: number; stale: number; rows: JdChangeBuilt[] };
  applied: {
    checked: number;
    changed: number;
    /** Imports with no recorded applied date: never compared. */
    excluded_imports: number;
    /** Applications that name no posting version, so no posting to compare. */
    no_posting_version: number;
    rows: JdChangeApplied[];
  };
}

/*
 * `GET /api/company-hiring` (T308). Per company, over the trailing `window_days`: postings first seen
 * (`new`) and how many of those are ELIGIBLE NOW (the posting's current deterministic verdict).
 * `applied` and `withdrawn` are jobs, all time. Abstain (`uncertain`) is not eligible and is not
 * counted as ineligible: `new` minus `eligible` is not an ineligible count. With no profile there
 * is no verdict at all, so every `eligible*` is `null` and `eligible_known` is false: never 0.
 */
export interface CompanyHiringRow {
  company_id: number;
  company: string;
  provider: string;
  watched: boolean;
  new: number;
  new_per_week: number;
  eligible: number | null;
  eligible_per_week: number | null;
  applied: number;
  withdrawn: number;
  /** The open, eligible-now posting first seen most recently; `null`: none, or eligibility unknown. */
  newest_open_eligible: { posting_id: number; title: string; age_days: number } | null;
}

export interface CompanyHiring {
  window_days: number;
  eligible_known: boolean;
  new: number;
  eligible: number | null;
  /** Companies with at least one new posting in the window. */
  companies: number;
  /** Top companies overall, by eligible per week. */
  rows: CompanyHiringRow[];
  /** Top watched companies, by the same order: a watched company can rank below the top overall. */
  watched_rows: CompanyHiringRow[];
}

/*
 * `GET /api/gaps?days=` (T383, T384, D-732). The requirement terms the leads delivered in the window
 * ask for, against the MASTER résumé. `leads` is every delivered job in the window whose rules
 * verdict is not ineligible; `share` is over `measured`, the leads whose description named a
 * recognized term, never over `leads`. `problem` set means no bucket could be computed: render it
 * as that named state, never as an all-gap table. `have` terms are counted (`have_terms`), not listed.
 */
export type GapLane = "apply" | "review" | "closed";
export type GapBucket = "gap" | "mentioned";

export interface GapTerm {
  term: string;
  bucket: GapBucket;
  leads: number;
  share: number;
  lanes: GapLane[];
  sources: Record<string, number>;
  /** Up to three posting ids, most recently delivered first; each is named in `Gaps.postings`. */
  examples: number[];
}

export interface GapPosting {
  posting_id: number;
  title: string;
  company: string;
  url: string | null;
}

export interface RisingTerm {
  term: string;
  bucket: GapBucket;
  leads: number;
  share: number;
  previous_leads: number;
  previous_share: number;
}

export interface Gaps {
  window_days: number;
  since: string;
  lane: string;
  problem: "no_resume" | "no_taxonomy" | null;
  leads: number;
  lanes: Record<GapLane, number>;
  measured: number;
  no_requirements: number;
  unmeasured: number;
  have_terms: number;
  terms: GapTerm[];
  postings: GapPosting[];
  /** The previous window of the same length. `comparable` is false unless both windows have 10
   *  measured leads; `rising` is then empty. */
  comparison: {
    since: string;
    leads: number;
    measured: number;
    comparable: boolean;
    rising: RisingTerm[];
  };
}

export interface RunsResponse {
  runs: RunSummary[];
}

/**
 * One nightly run's point on the trend sparklines (`GET /api/runs/trends`, oldest first). Every
 * measurement is `null` when it was not measured — a funnel gone, or older than the stage clock —
 * and a null is a gap in the line, never a zero.
 */
export interface RunTrendPoint {
  id: number;
  started: string | null;
  finished: string | null;
  /** Wall clock from the run row. */
  seconds: number | null;
  new_count: number | null;
  /** Seconds per stage name, from the run's stage clock. `null`: the run was not timed. */
  stage_seconds: Record<string, number> | null;
  /** Candidate (eligible or uncertain) verdicts this run itself produced. */
  newly_eligible: number | null;
  resumes_built: number | null;
}

export interface RunTrends {
  /** Every stage any listed run timed, in the newest run's order. */
  stage_names: string[];
  runs: RunTrendPoint[];
}

/* `GET /api/board-health`, from `store/board_health_queries.load_board_health` (T305). */

/** A board that needs an action. `issue` is open-ended on purpose: the server maps a status it
 * does not recognise to `unknown`, and the page must render a key it has never seen. */
export interface BoardHealthRow {
  company_id: number;
  name: string;
  provider: string;
  slug: string;
  issue: string;
  label: string;
  action: string;
  last_health: string | null;
  scan_status: string | null;
  error: string | null;
  reported_total: number | null;
  enumerated: number | null;
  /** `reported_total - enumerated` when both were measured and differ; positive = not reached. */
  missing: number | null;
  scanned_at: string | null;
}

export interface BoardHealthProvider {
  provider: string;
  boards: number;
  healthy: number;
  dead: number;
  unreachable: number;
  error: number;
  mismatch: number;
  partial: number;
  empty: number;
  unknown: number;
  gated_boards: number;
  gated_postings: number;
  seconds_avg: number | null;
  seconds_max: number | null;
}

export interface BoardHealthSlowest {
  company_id: number;
  name: string;
  provider: string;
  seconds: number;
  scan_status: string;
  scanned_at: string;
}

export interface BoardHealthResponse {
  providers: BoardHealthProvider[];
  boards: BoardHealthRow[];
  slowest: BoardHealthSlowest[];
  watched_boards: number;
}

/* The funnel artifact, passed through by `GET /api/runs/{run_id}`. Keys transcribed from
 * `reports/run_funnel.funnel_to_dict`; only what the page renders is typed. */

export interface FunnelDrop {
  reason: string;
  count: number;
  note: string;
}

export interface FunnelStage {
  name: string;
  entered: number | null;
  advanced: number | null;
  drops: FunnelDrop[];
  reconciled: boolean | null;
  instrumented: boolean;
  /** One drop bucket is the remainder of the others, so `reconciled` holds by construction. */
  derived: boolean;
  note: string;
  run_scoped_attribution: Record<string, number> | null;
}

/**
 * The final gate's readout (`gate_to_dict`). `instrumented: false` with every count `null` is a
 * run whose gate was never armed — NOT a block of zeros, which would claim a measurement nobody
 * took. `null` for the whole block is an artifact older than the gate, which says the same thing.
 */
export interface FunnelGate {
  instrumented: boolean;
  judged: number | null;
  eligible: number | null;
  ineligible: number | null;
  uncertain: number | null;
  /** Batches the judge could not reach, cleared fail-open. The one count that changes what the
   * reader does with the leads, so it is never rendered in the same weight as the others. */
  failed_open_batches: number | null;
}

/** Wall clock between two pipeline stage boundaries. The whole list is `null` on an artifact that
 * predates the measurement; `[]` would claim a run that spent no time anywhere. */
export interface FunnelStageDuration {
  name: string;
  seconds: number;
}

/**
 * One JD-acquisition lane's work (`LaneReport`). `counts` carries all ten `AcquisitionOutcome`
 * keys every time, so a 0 in it is MEASURED — the map is rendered whole rather than filtered to
 * its non-zero members. `fetch_seconds`/`apply_seconds` are `null` for NOT MEASURED, never 0.0.
 */
export interface FunnelLane {
  name: string;
  counts: Record<string, number>;
  attempted: number;
  resolved: number;
  /** Carried, never derived as `resolved === 0`: a lane with nothing to do is not an outage. */
  is_silent_outage: boolean;
  admitted: string[];
  refused: string[];
  search_pages: { url: string; pages: number }[];
  fetch_seconds: number | null;
  apply_seconds: number | null;
  stage_elapsed_seconds: number | null;
}

export interface FunnelCoverage {
  leads_measured: number;
  leads_with_fraction: number;
  mean_fraction: number | null;
  median_fraction: number | null;
  top_missing: { term: string; count: number }[];
}

/* `GET /api/source-yield` (T306): per discovery source, all time. A job counts once, for the
 * source of its first delivered posting. */
export interface SourceYieldResponse {
  sources: Record<string, { built: number; applied: number }>;
}

/* `GET /api/build-economics` (T310). One row per nightly delivery run, newest first. `built` counts
 * rendered résumés; `not_rendered` counts review-lane stubs, which cost no build. No per-lead tailor
 * time is stored, so `seconds_per_resume` is the run's whole tailor stage divided by `built`: an
 * average, and an upper bound. `null` when the run was not timed or built nothing, never 0. */
export interface BuildEconomicsRun {
  id: number;
  finished: string | null;
  built: number;
  not_rendered: number;
  tailor_seconds: number | null;
  seconds_per_resume: number | null;
}

/* Where every built résumé (a job, counted once at its first delivery) ended up. `open` is still
 * waiting and is NOT wasted; closed + skipped are the wasted builds. `settled_rate` leaves `open`
 * out of the denominator. */
export interface BuildOutcomes {
  built: number;
  applied: number;
  closed: number;
  skipped: number;
  open: number;
  apply_rate: number | null;
  settled_rate: number | null;
}

export interface BuildEconomics {
  runs: BuildEconomicsRun[];
  /** Leads delivered with no rendered PDF (a review-lane stub or a failed compile); outside every count here. */
  not_rendered_leads: number;
  /** Leads whose first dated application came before their first rendered résumé; outside every count here. */
  applied_before_build_leads: number;
  totals: BuildOutcomes;
  boards: (BuildOutcomes & { board: string })[];
}

/* `GET /api/judge-agreement` (T304). Each LLM verdict paired with the newest deterministic verdict
 * on the SAME input; `none` is an LLM row with no deterministic partner, never folded. */
export interface JudgeAgreementRun {
  run_id: number | null;
  total: number;
  agree: number;
  cells: { deterministic: string; llm: string; count: number }[];
}

export interface JudgeAgreement {
  /** `final_gate` (can block) and `advisory` (cannot), newest run first, at most 14 each. */
  lanes: Record<string, JudgeAgreementRun[]>;
  final_gate_splits: number;
  split_rules: { rule_id: string; count: number }[];
  splits: { posting_id: number; title: string; company: string; deterministic: string; llm: string }[];
}

/* `GET /api/near-misses` (T303): open postings blocked by exactly one unmet requirement. */
export interface NearMissSample {
  posting_id: number;
  title: string;
  company: string;
  requirement: string;
  /** The span of the evaluated posting version's frozen body that the requirement quotes. */
  quote: string;
}

export interface NearMissRule {
  rule_id: string;
  /** Postings whose only blocking unmet requirement is this rule's and that abstain on nothing. */
  count: number;
  /** Postings with this one unmet requirement AND an abstain on a blocking rule: never in `count`. */
  with_abstain: number;
  requirements: { text: string; count: number }[];
  samples: NearMissSample[];
}

export interface NearMisses {
  /** False when the store has no profile: every number below is then 0. */
  profile: boolean;
  /** Open postings whose current verdict is ineligible. */
  blocked: number;
  /** Of those, how many hold exactly one blocking unmet requirement, before the title and location gates. */
  one_unmet: number;
  /** The cohort: one blocking unmet requirement, no blocking abstain, passes the title and location gates. */
  near_misses: number;
  with_abstain: number;
  /** The one-unmet postings the gates left out, by the clause that vetoed them. */
  gated_out: { clause: string; count: number }[];
  rules: NearMissRule[];
}

/* `GET /api/near-misses`: the newest stored report, computed at the end of each nightly run
 * (it takes about two minutes, too long for a page load). `available: false` until the first. */
export type NearMissesResponse =
  | { available: false }
  | ({ available: true; run_id: number } & NearMisses);

/* `GET /api/withdrawals` (T311): one row per withdrawn application, newest first. */
export interface Withdrawal {
  application_id: number;
  kind: "after_applying" | "before_applying";
  withdrawn_at: string;
  /** Only for `after_applying`. */
  days_after_applying: number | null;
  note: string | null;
  job_id: number;
  posting_id: number | null;
  title: string | null;
  company: string | null;
}

/* `GET /api/form-questions` (T312). `answered` says only that a standing answer exists; the answer
 * text is never sent. `answered` is `null` on every row (and `answers_readable` false) when
 * `answers.yaml` could not be read. `forms` splits the stored forms by why each did or did not
 * count and sums to `stored`. Abstain is its own number and never in a question's count. */
export interface FormQuestion {
  question: string;
  count: number;
  answered: boolean | null;
}

export interface FormQuestionBank {
  forms: {
    stored: number;
    eligible: number;
    abstain: number;
    ineligible: number;
    unevaluated: number;
    closed: number;
    superseded: number;
    no_questions: number;
  };
  answers_readable: boolean;
  distinct: number;
  unanswered: number | null;
  standard_fields: string[];
  questions: FormQuestion[];
}

export interface FunnelSource {
  provider: string;
  board_slug: string;
  company_source: string;
  open_postings: number;
  unique: number | null;
  assisted: number | null;
  eligible: number;
  leads: number;
  applied: number;
}

/* The funnel's per-rule abstain report (`run_funnel.funnel_to_dict["abstain"]`), over the CURRENT
 * evaluation of every open posting. Counts are requirement ROWS, not postings. `abstain_rate` is
 * `null` over zero rows — undefined, never 0%. */
export interface FunnelAbstainRule {
  rule_id: string;
  family: string;
  observed: number;
  met: number;
  unmet: number;
  abstained: number;
  abstain_rate: number | null;
  never_fired: boolean;
  fully_abstaining: boolean;
  not_applicable: boolean;
}

export interface FunnelAbstain {
  rules: FunnelAbstainRule[];
  rule_count: number;
  never_fired: number;
  not_applicable: number;
  fully_abstaining: number;
  out_of_catalog: string[];
  out_of_catalog_rows: number;
  unattributed_rows: number;
  total_rows: number;
}

export interface RunFunnel {
  artifact_version: number;
  run_id: number;
  started_at: string | null;
  finished_at: string | null;
  reconciles: boolean;
  /**
   * The REASON the run ended fatally, not a flag: `fatal: str | None` in `reports/run_funnel.py`.
   * Typed as a boolean it truth-tested correctly and printed nothing, which is the whole of the
   * diagnostic thrown away.
   */
  fatal: string | null;
  errors: string[];
  gate: FunnelGate | null;
  /** `null` means the run predates the measurement, so no stage card shows a duration. */
  stage_durations: FunnelStageDuration[] | null;
  /** `[]` when no lane ran this run — a measured absence, unlike a missing key. */
  lanes: FunnelLane[];
  stages: FunnelStage[];
  /** Absent on an artifact older than the report. */
  abstain?: FunnelAbstain;
  coverage: FunnelCoverage;
  scan: {
    ran: boolean;
    boards_attempted: number | null;
    boards_complete: number | null;
    boards_partial: number | null;
    boards_unchanged: number | null;
    boards_failed: number | null;
    /** T340. Absent from an artifact written before it. */
    boards_head?: number | null;
    postings_seen: number | null;
  };
  sources: FunnelSource[];
}
