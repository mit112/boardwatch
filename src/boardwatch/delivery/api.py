"""JSON payloads for the local review app (design §7.1). No HTTP, no sockets, no logging.

`server.py` owns the socket, the token and the headers; this module owns the answers. The split
is what makes the payload rules testable without a listener, and it is also what keeps both halves
honest about their own responsibilities: nothing here writes a status code, and nothing in
`server.py` decides what a field means.

**Nothing here calls `rank_open_postings`.** That function is a writer three times over — it runs
the extraction preflight, inserts eligibility evaluations, and mints a `runs` row through
`ensure_run` — so a page load reaching it would create a phantom run every time the browser
refreshed (design §6.3), the automated form of the empty run already sitting in the live store.
The pieces of it this module needs are the *pure* ones, called directly: `score_posting`,
`why_summary`, `role_verdict` and `coverage_report`. Everything else here is a select.

Four fields are computed live rather than read, and each is labelled "as of now" in the UI because
that is what it is (design §6.2):

* `score` and `why` — `rank/heuristic.score_posting` over the profile and the posting's stored
  taxonomy extraction. Never persisted, so for a lead delivered three days ago this is the current
  answer and not the run's. **No extraction is created here.** `show` calls `run_preflight` before
  scoring; that writes, so this reads whatever extraction the last run left and scores without one
  when there is none, which the ranker already has a defined answer for (a neutral coverage prior).
* `coverage` — `tailor/coverage.coverage_report` over the frozen JD body and the MASTER résumé.
  Its `fraction` is `None` over an empty denominator, which is exactly the thin-JD case, so
  `thin_jd` is derived from it rather than from a second opinion about what a thin JD is. The JD
  half of it is memoized per `posting_version_id` (`_TermCache`); it is the one expensive thing
  on the render path and, the version table being append-only, the one thing that cannot change.
* `off_target` / `off_target_reason` — `rank/role_gate.role_verdict`, which returns the text it
  matched. That string is the whole point: a veto that cannot be traced to the words that caused
  it is not auditable, and re-deriving "off target" from a title pattern written here would be a
  second, wrong opinion about a shipped gate.

`off_target` is `out_of_field` only, never `uncertain`. About a third of the delivered set
classifies `uncertain` (design §6.4: 69 of 220) and `uncertain` is not a veto — badging it "off
target" would assert a decision the gate declined to make, which is the same error as folding an
abstain into a neighbour.

`review_reason` is therefore a SEPARATE field and `off_target` must never be stretched to stand in
for it. It names which member of `review_gate.ReviewReason` held the lead, and it comes from
`delivery_queries.lane_decision` — the SAME call the two lists are split by, so the reason on a row
and the lane the row arrived in are one decision and cannot disagree (D-332). It is `None` for
every apply-lane row, and `None` for a closed one, which makes `review_reason is not None` and
"this row came in `review`" the same statement.
The two fields answer different questions: `off_target` is `out_of_field` alone, while the lane also
holds a confirmed non-US location and a title the role gate merely could not call software, so
most review leads carry a reason and no badge.

`rank` is deliberately not a field. The rows arrive ordered, so rank is the array position; a
field for it could disagree with the order it describes.

**Two names are imported private from `delivery/queue.py`** — `_index` and `_identity_hash`. Both
are the queue's own answer to a question this module has to ask (which folder is this lead's, and
what is this lead's stable identity), and re-deriving either here would put a second opinion
against the module that writes the folders. `_index` in particular identifies a folder by the
`posting_id` inside its `details.json` and never by its name, which is design §4.1's rule; a
reimplementation that globbed for a planned name would break the moment the owner renamed a
folder, and would break silently.
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import subprocess
import threading
from collections import OrderedDict
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from functools import cache, partial
from itertools import repeat
from pathlib import Path
from typing import Any, get_args

from sqlalchemy import Connection, Row, and_, func, select

from boardwatch.core.clock import to_naive_utc, utcnow
from boardwatch.core.lineage import META_PREFIX
from boardwatch.core.settings import Settings
from boardwatch.core.text_overlap import text_digest
from boardwatch.delivery.answers import (
    IDENTITY_FIELDS,
    RESUME_FILENAME,
    WORK_AUTH_FIELDS,
    AnswersError,
    AnswersPanel,
    load_answers,
)
from boardwatch.delivery.apply_routes import ApplyRoute, ApplyRoutes, load_apply_routes
from boardwatch.delivery.names import NameBudgetError, plan_lead_names
from boardwatch.delivery.queue import (
    APPLIED_DIR,
    _as_int,
    _file_sha256,
    _identity_hash,
    _index,
    _read_details,
)
from boardwatch.delivery.review_gate import CLOSED_DIR, REVIEW_DIR, ReviewReason
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.engine import ENGINE_KIND, engine_version
from boardwatch.eligibility.facts import ProfileRowInvalid, parse_facts, parse_policy
from boardwatch.eligibility.preflight import current_identity
from boardwatch.extract.pay import Pay, pay_in_columns, pay_in_text
from boardwatch.extract.taxonomy import Taxonomy, TaxonomyError, load_taxonomy
from boardwatch.projection.errors import ProjectionError
from boardwatch.projection.shell import load_shell
from boardwatch.rank.explain import why_summary
from boardwatch.rank.heuristic import (
    generic_title_tokens_for,
    hard_filter_verdict,
    profile_view_from_row,
    score_posting,
)
from boardwatch.rank.job_tiers import (
    TIER_OF,
    EmployerLists,
    JobFacts,
    Tier,
    TierReason,
    asks_for_a_year,
    board_employer,
    load_employer_lists,
    read_employer,
    says_entry,
    tier_reason,
)
from boardwatch.rank.leveling import FieldTier, rank_tier
from boardwatch.rank.role_gate import taxonomy_role_verdict
from boardwatch.rank.role_taxonomy import declared_field, load_role_taxonomy
from boardwatch.rank.slate_order import (
    PAGE_NEW_DAYS,
    RECENT,
    RECENT_DAYS,
    REST,
    age_band,
    cut_group,
    unread_entry_title,
)
from boardwatch.rank.sponsors import (
    SponsorIndex,
    facts_need_sponsorship,
    load_sponsor_index,
)
from boardwatch.rank.title_band import load_entry_tier
from boardwatch.rank.work_kinds import kinds_named, work_kinds
from boardwatch.store.application_destinations import effective_apply_url
from boardwatch.store.applications import (
    APPLIED_STATUSES,
    ApplicationStatus,
    AppliedTwin,
    applied_identical_jds,
    applied_job_ids,
    get_application,
    get_application_events,
    latest_sent,
    latest_sent_by_application,
)
from boardwatch.store.build_economics_queries import built_per_run, lead_outcomes
from boardwatch.store.company_hiring_queries import (
    RecentApplication,
    recent_applications_by_company,
)
from boardwatch.store.delivery_queries import (
    STATUS_CLOSED,
    STATUS_UNVERIFIABLE,
    AppliedRow,
    QueueDetail,
    QueueRow,
    applied_rows,
    delivered_unapplied,
    lane_decision,
    past_application_limit,
    queue_detail,
    standing_leads,
)
from boardwatch.store.form_question_bank_queries import form_question_bank
from boardwatch.store.freshness_queries import (
    RepostProbe,
    earlier_closures,
    reopen_counts,
    restamped_days,
)
from boardwatch.store.lane_twins import rejected_by_own_ad
from boardwatch.store.near_miss_queries import near_misses
from boardwatch.store.owner_holds import owner_holds
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.queries import CurrentVersion, current_posting_versions, get_profile, run_kind
from boardwatch.store.queue_state import (
    disputed_job_ids,
    followup_job_dates,
    manual_job_ids,
    reported_job_ids,
    skipped_job_ids,
)
from boardwatch.store.run_funnel_queries import TAILORED_KIND, count_tailored_artifacts
from boardwatch.store.tables import (
    artifacts,
    companies,
    extractions,
    job_dispositions,
    posting_versions,
    postings,
    runs,
)
from boardwatch.tailor.coverage import (
    CoverageReport,
    coverage_report,
    requirement_terms,
    resume_fact_skills,
    resume_prose_skills,
)
from boardwatch.tailor.load import ResumeLoadError, load_resume

#: `extractions.kind` for the taxonomy pass, as every other reader spells it
#: (`cli/show_cmd.py`, `cli/top_cmd.py`, `reports/notify.py`).
TAXONOMY_KIND = "taxonomy"

#: How many runs the runs page offers. The picker is for "which recent run", not an archive.
RUNS_LIMIT = 20
# How many nightly runs the trend sparklines span (T299).
TRENDS_LIMIT = 30

#: Hard cap on the `requirement_terms` memo below. The skill-gaps panel (T384) reads every delivered
#: job in two windows of up to `GAPS_MAX_DAYS` each, and a busy store delivers several thousand jobs
#: in 30 days; the queue's entries are among them. A cap under two windows would parse every render
#: again (D-733). It is a CAP rather than an absence of one because an unbounded dict over a corpus
#: that grows every day is a leak on a slow fuse.
TERM_CACHE_MAX = 15_000

#: Fewest unparsed JD bodies `_parse_bodies` hands to a process pool (T383).
PARALLEL_PARSE_MIN = 500

#: The application-status catalog, read off the `ApplicationStatus` alias rather than restated, so
#: the band's cells and the column's CHECK constraint can never name different sets.
APPLICATION_STATUSES: tuple[str, ...] = get_args(ApplicationStatus)

#: The statuses the applied page may move an application to. `interested` is left out: it means a
#: lead was tracked before anything was sent, and the page lists applications that were.
SETTABLE_STATUSES: tuple[str, ...] = ("applied", "interviewing", "offer", "rejected", "withdrawn")

#: The statuses that are an employer's answer. `withdrawn` is the owner's own move, so it is not.
RESPONSE_STATUSES: tuple[str, ...] = ("interviewing", "offer", "rejected")

#: An application still at `applied` with nothing logged for this many days has gone quiet. Three
#: weeks, because most employers that answer at all do so inside that window, and a shorter one
#: would flag applications that are merely waiting.
QUIET_AFTER_DAYS = 21

#: Cap on one ledger note, in characters. A note is a line about a call or an email, not a document.
NOTE_MAX_CHARS = 2_000

#: Last resort for the owner's name, used only in the PDF's download filename. Never a person's
#: name: a hardcoded one would be wrong for every user but one (CLAUDE.md, multi-tenancy).
FALLBACK_OWNER_NAME = "owner"

#: One `subprocess.run` argv per platform, or nothing. Shape taken from `notify/desktop.py`,
#: including the injectable runner, so no test spawns a real file manager.
Runner = Callable[[list[str]], int]

#: One memo generation's identity: the store whose `posting_version_id`s the entries are keyed on,
#: the taxonomy version that parsed the bodies, and the master résumé's fingerprint. NOT part of
#: any entry's key — see `_TermCache`. The store is in here because a version id is only unique
#: WITHIN a store: one process serves one data dir, but the test suite builds a fresh store per
#: test in a single process, and there id 1 means a different body every time.
CacheIdentity = tuple[str, str, str]


@dataclass(frozen=True)
class ApiContext:
    """Everything the payload functions need that is not the connection.

    `out_root` and `queue_root` are separate and both resolved: the applications root holds the
    canonical PDFs and the per-run funnels, the queue root holds the copies. A path is checked for
    containment under whichever of the two it is supposed to be inside, never under "a root".
    """

    settings: Settings
    out_root: Path
    queue_root: Path
    owner_name: str
    platform: str


@dataclass(frozen=True)
class LiveFacts:
    """What was recomputed for one lead at request time. Every field is "as of now"."""

    score: float | None
    why: str | None
    coverage: CoverageReport | None
    role: str
    role_reason: str
    # The ranker's tier under today's verdicts (`rank.leveling.rank_tier`): the lists sort by it
    # before score, so a new-grad role is not shown below an off-target one (D-688).
    tier: int
    # `rank.job_tiers.says_entry`. None: the profile does not target entry-level jobs, so nothing
    # asks.
    says_entry: bool | None
    # `rank.job_tiers.asks_for_a_year`.
    asks_for_a_year: bool
    # The kinds of work the title names (`rank.work_kinds`). Empty: it names none.
    kinds: list[str]
    # The pay range the board filed, else the first one in the job's text. None: none was found.
    pay: Pay | None


class PdfIssue(StrEnum):
    """Why a PDF cannot be served. Typed at the return site so `server.py` maps an issue to a
    status code instead of matching prose, and so `OUTSIDE_ROOT` can never be reported as an
    ordinary absence — a path escaping the output root is a refusal, not a missing file."""

    NO_LEAD = "no_lead"
    NO_PDF = "no_pdf"
    OUTSIDE_ROOT = "outside_root"
    MISSING_FILE = "missing_file"


@dataclass(frozen=True)
class PdfFile:
    """A PDF that resolved, exists, and is contained under the applications root."""

    path: Path
    filename: str


# ------------------------------------------------------------------------------------- the queue


def local_today() -> date:
    """Today in the SERVER's own zone, which is what a follow-up date means.

    `date.today()` and never `utcnow().date()`. A follow-up is a day on the owner's wall calendar,
    so one set for today has to read as due from 00:00 local — whereas a UTC date reads as due
    from 19:00 the previous evening in CDT, which would surface the whole of tomorrow's list one
    working day early, every day.
    """
    return date.today()


def _iso_utc(dt: datetime | None) -> str | None:
    """A stored datetime as ISO-8601 carrying an explicit `+00:00`, or None.

    The store's convention is NAIVE UTC (`core/clock.utcnow` strips tzinfo), and `.isoformat()`
    on such a value emits no offset — which the browser then parses as LOCAL time, so every time
    on the page was wrong by the owner's UTC offset. The attach lives in ONE function because
    four payload sites need it and four hand-written `.replace(tzinfo=UTC)` calls would drift.
    `to_naive_utc` first so an already-aware value is converted rather than relabelled.
    """
    return None if dt is None else to_naive_utc(dt).replace(tzinfo=UTC).isoformat()


def queue_payload(conn: Connection, ctx: ApiContext) -> dict[str, Any]:
    """`GET /api/queue`: see `queue_and_limits`, which it is without the second answer."""
    return queue_and_limits(conn, ctx)[0]


def queue_and_limits(conn: Connection, ctx: ApiContext) -> tuple[dict[str, Any], frozenset[int]]:
    """`GET /api/queue`: every delivered, unapplied, unskipped, unreported, non-ineligible lead,
    ranked now, split into the APPLY lane (`rows`) and the REVIEW lane (`review`), with the
    owner's apply-by-hand leads in their own list (`manual`, the `_manual` folder).

    The split is `delivery.review_gate.lane`, the same single definition the folder tree uses
    (D-332), so `rows` holds exactly what `~/boardwatch-queue`'s top level holds and `review`
    holds exactly what `_review` holds. `rows` is therefore a blind-apply list and says so.

    Ineligible leads are excluded from BOTH and reported in `counts.ineligible` instead. Their
    folders drain to `_ineligible`, so listing them here would make the page and the folder tree
    disagree about the same lead. A review lead is the opposite case and is NOT excluded: it is
    work to look at, so it is listed under its own key rather than hidden.

    Ranked here rather than in the store because the score is not persisted (design §6.2). The
    sort is stable, so leads that score equally — and every lead when there is no profile to score
    against — keep `delivered_unapplied`'s most-recent-delivery-first order rather than an
    arbitrary one.

    With it, the jobs held as past their employer's application limit: the detail pane needs that
    for one lead, and only the whole list says which they are.
    """
    # A reported lead is one the owner flagged as wrongly-called-eligible, held for investigation
    # rather than applied to. It leaves the queue exactly as a skip does — same exclusion, its own
    # `queue.reported.*` key — so `delivered_unapplied` excludes both sets at once. Its own count
    # cell below keeps `in_queue` free of an unexplained remainder, the same rule skip follows.
    excluded = set(skipped_job_ids(conn)) | set(reported_job_ids(conn))
    # NOT an exclusion, and it is here beside the two that are so the contrast is visible: a
    # follow-up is a note ON a lead, so it filters nothing. Read ONCE for the whole page, like
    # every other `app_state` prefix scan on this path.
    follow_ups = followup_job_dates(conn)
    # One statement for the whole page, whatever its size (T125). A note, like the follow-up.
    twins = applied_identical_jds(conn)
    # One read for the whole page too (T401): the jobs applied to per employer, last 30 days.
    recent = recent_applications_by_company(conn, utcnow())
    every, lane_copy = standing_leads(conn, skipped=excluded)
    # An ineligible lead is not work: it is drained to `_ineligible` on disk, so the page must
    # not list it either, or the folder tree and the page disagree about the same lead. It is
    # COUNTED though — see `_counts`. Silently dropping rows from a report is the failure this
    # repository treats an unreported abstain as.
    # Closed is taken out FIRST, matching `_wanted_location`'s precedence exactly: a lead that
    # is both closed and ineligible drains to `_closed` on disk, so counting it as ineligible here
    # would make the page and the folder tree disagree about the same lead — the one failure this
    # module's whole design is arranged against. `row.closed` is `status == "closed"` and never
    # `!= "open"`, so an `unverifiable` posting stays listed as the live work it is.
    closed_rows = [row for row in every if row.closed]
    # The owner's apply-by-hand list: its own list, like `review`, and not work for Jobs to explore.
    # Below `closed` and above `ineligible`, as `_wanted_location` ranks `_manual`, so this list and
    # that folder name the same leads — a manual lead the rules later reject stays listed here.
    manual = manual_job_ids(conn)
    held = owner_holds(conn)
    held_rows = [row for row in every if not row.closed and row.job_id in held]
    manual_rows = [row for row in every if not row.closed and row.job_id in manual
                   and row.job_id not in held]
    rest = [row for row in every if not row.closed and row.job_id not in manual
            and row.job_id not in held]
    # Lane and requisition copies share `_lane_copy` on disk (D-655) and leave both page lists.
    # Below `ineligible`, as `_wanted_location` ranks it, and asked of the ONE predicate the folder
    # tree asks, so the two cannot disagree about which leads it names.
    open_rows = [row for row in rest if not _rejected(row)]
    kept = [row for row in open_rows if row.posting_id not in lane_copy]
    drained = len(rest) - len(open_rows)
    facts = _live_facts(conn, ctx.settings, [*kept, *manual_rows])
    # Read per request like the rest of this payload: job-apps rewrites these ledgers during a pass.
    routes = load_apply_routes(ctx.settings.config_dir)

    now = utcnow()

    def rank_key(row: QueueRow) -> tuple[int, tuple[int, bool, bool, float]]:
        # Jobs found in the last days open every list (T489, owner), then all others as one part.
        age = age_band(row.first_seen, row.posted_at, now, new_days=PAGE_NEW_DAYS)
        return min(age, RECENT), _rank_key(row, facts[row.posting_id], routes)

    # The SAME split the folder tree uses, from the SAME call (D-332). Calling `lane_decision`
    # rather than re-deriving "is this appliable" here is the whole point: a second opinion in
    # this module is how the page and the drain start disagreeing about one lead, which is the
    # defect `_ineligible` and `_review` both exist to prevent. Taking the whole ROW is what makes
    # that structural rather than a convention — there is one argument list, in
    # `delivery_queries.lane_decision`, and nothing here to hand-copy out of step with it.
    #
    # `posting_closed` rides on the row and is provably False here, `kept` having already excluded
    # every closed row. It is passed anyway, for the reason it always was: if `kept` ever stops
    # excluding them, this is what keeps them out of the blind-apply list.
    lanes = {r.posting_id: lane_decision(r).lane for r in kept}
    apply_rows = sorted((r for r in kept if lanes[r.posting_id] == ""), key=rank_key)
    review_rows = sorted((r for r in kept if lanes[r.posting_id] != ""), key=rank_key)
    manual_rows.sort(key=rank_key)
    # T402: the freshness cues of every listed lead, in one read each, like the notes above.
    fresh = _freshness(conn, [*apply_rows, *review_rows, *manual_rows])
    payload: dict[str, Any] = {
        "held": [{"posting_id": row.posting_id, "job_id": row.job_id,
                  "title": row.title, "company": row.company,
                  "reason": held[row.job_id].reason,
                  "held_at": held[row.job_id].held_at.isoformat()} for row in held_rows],
        "rows": [
            _row_json(
                row,
                facts[row.posting_id],
                ctx,
                follow_ups.get(row.job_id),
                twins.get(row.posting_id, []),
                recent.get(row.company_id, []),
                fresh[row.posting_id],
            )
            for row in apply_rows
        ],
        # Its own list, NOT an exclusion. These leads are real work — they are held for a look
        # rather than blind-applied — so dropping them from the payload would hide ~30% of the
        # delivered set behind a folder the page never mentions. `off_target` cannot stand in for
        # this: it is `out_of_field` ONLY, never `uncertain` (see this module's docstring), so most
        # review leads carry no flag at all and were previously indistinguishable on the page.
        "review": [
            _row_json(
                row,
                facts[row.posting_id],
                ctx,
                follow_ups.get(row.job_id),
                twins.get(row.posting_id, []),
                recent.get(row.company_id, []),
                fresh[row.posting_id],
            )
            for row in review_rows
        ],
        "manual": [
            _row_json(
                row,
                facts[row.posting_id],
                ctx,
                follow_ups.get(row.job_id),
                twins.get(row.posting_id, []),
                recent.get(row.company_id, []),
                fresh[row.posting_id],
            )
            for row in manual_rows
        ],
        "counts": _counts(
            conn,
            apply_rows,
            ineligible=drained,
            review=len(review_rows),
            closed=len(closed_rows),
            lane_copy=len(open_rows) - len(kept),
            manual=len(manual_rows),
            held=len(held_rows),
            follow_ups=follow_ups,
        ),
        # A capability flag, not a preference: the button is hidden where the platform has no
        # file-manager handler, because a control that can only fail is worse than no control.
        "meta": {"reveal_supported": reveal_supported(ctx.platform)},
    }
    for lane in ("rows", "review"):
        for served in payload[lane]:
            served["apply_route"] = routes.route(
                posting_id=served["posting_id"], apply_url=served["apply_url"]
            ).value
            # A route the config can explain says so on the row. `None` is "no reason known",
            # never "no route": the route is the enum above, this is only its annotation.
            served["apply_route_reason"] = routes.reason(
                posting_id=served["posting_id"], apply_url=served["apply_url"]
            )
    # The owner's move outranks the URL, whatever host the link is on. It stays until moved back.
    for served in payload["manual"]:
        served["apply_route"] = ApplyRoute.HAND.value
        served["apply_route_reason"] = routes.reason(
            posting_id=served["posting_id"], apply_url=served["apply_url"]
        )
    payload["apply_routes"] = {"configured": routes.configured, "problem": routes.problem}
    employers = _employers(conn, ctx)
    _attach_sponsor_seen(employers, [*payload["rows"], *payload["review"], *payload["manual"]])
    payload["sponsors"] = {"problem": employers.index.problem if employers.needs else None}
    # A tier is for the jobs applied to by hand: a job the owner's tool can send waits for no one,
    # and a review job is held for a reason that comes before how good it is.
    _attach_job_tier(
        conn, employers,
        [row for row in [*payload["rows"], *payload["manual"]]
         if row["apply_route"] != ApplyRoute.AUTO.value],
        facts, now,
    )
    payload["job_tiers"] = {"problem": employers.lists.problem}
    # `past_application_limit`'s answer: a skipped or reported job never competes for a place.
    return payload, frozenset(row.job_id for row in every if row.application_limit_reached)


def _rank_key(
    row: QueueRow, fact: LiveFacts, routes: ApplyRoutes
) -> tuple[int, bool, bool, float]:
    # A `last_hosts` lead goes after every other lead in its tier (D-716). No judged group here, as
    # on the slate (T468): the leads read above level are not in this list.
    return (fact.tier, routes.is_last(row.apply_url), fact.score is None, -(fact.score or 0.0))


def best_first(conn: Connection, settings: Settings, rows: Sequence[QueueRow]) -> list[QueueRow]:
    """`rows` best match first, whatever their age. An employer's application limit keeps the first
    ones (T451): the owner ruled that the best stay, so the page's new-jobs-first part (T489) is
    left out here on purpose. A job found today does not take the place of a better one."""
    facts = _live_facts(conn, settings, rows)
    routes = load_apply_routes(settings.config_dir)
    return sorted(rows, key=lambda row: _rank_key(row, facts[row.posting_id], routes))


#: Holds that say nothing against a job: nothing has read its current text.
_NOT_READ_YET: frozenset[ReviewReason] = frozenset(
    {"unevaluated", "no_requirements_found", "revised_since_build"}
)


@dataclass(frozen=True)
class _Employers:
    """What one request knows about employers. Read per request, like `load_apply_routes`."""

    index: SponsorIndex
    lists: EmployerLists
    #: The profile declares `needs_sponsorship`.
    needs: bool


def _employers(conn: Connection, ctx: ApiContext) -> _Employers:
    needs = False
    profile_row = get_profile(conn)
    if profile_row is not None:
        try:
            needs = facts_need_sponsorship(parse_facts(profile_row.eligibility_facts_json))
        except ProfileRowInvalid:
            pass  # the page must still render; the engine paths refuse this row loudly
    config_dir = ctx.settings.config_dir
    return _Employers(load_sponsor_index(config_dir), load_employer_lists(config_dir), needs)


def _attach_sponsor_seen(employers: _Employers, served_rows: Sequence[dict[str, Any]]) -> None:
    """Set `sponsor_seen` and `staffing` on every served row.

    `sponsor_seen` is what the page says about visa filings, else `None`: for no record, a profile
    that does not declare `needs_sponsorship`, and an index that is missing or unusable. It is
    never "does not sponsor": a record is evidence an employer filed, and its absence is evidence
    of nothing. `staffing` is about the employer, not the reader, so it needs no profile; `None` is
    "no record and no list of the owner's says".
    """
    for served in served_rows:
        record = employers.index.lookup(served["company"])
        served["staffing"] = read_employer(
            served["company"], employers.index, employers.lists
        ).staffing
        served["sponsor_seen"] = (
            None
            if record is None or not employers.needs
            else {
                "computing_rows": record.computing_rows,
                "computing_low_wage_rows": record.computing_low_wage_rows,
                "latest_decision": record.latest_decision,
            }
        )


def _attach_job_tier(
    conn: Connection,
    employers: _Employers,
    served_rows: Sequence[dict[str, Any]],
    facts: Mapping[int, LiveFacts],
    now: datetime,
) -> None:
    """Set `job_tier` on the rows that have one: every row given, for a profile that targets
    entry-level jobs. The tiers are built around new-grad jobs, so for anyone else there are none.
    """
    reasons: dict[int, TierReason] = {}
    for served in served_rows:
        held = served["review_reason"]
        fact = facts[served["posting_id"]]
        if fact.says_entry is None:
            continue
        posted = served["posted_days"]
        found = to_naive_utc(datetime.fromisoformat(served["first_seen"]))
        reasons[served["posting_id"]] = tier_reason(
            JobFacts(
                title=served["title"],
                says_entry=fact.says_entry,
                asks_for_a_year=fact.asks_for_a_year,
                judged=served["judge_verdict"],
                # Only a job the owner moved to Apply by hand is listed with a hold on it. One
                # that waits to be read is "not judged", as long as the judge has not read it.
                contradicted=held is not None and not (
                    served["judge_verdict"] is None and held in _NOT_READ_YET
                ),
                age_days=posted if posted is not None else (now - found).days,
            ),
            read_employer(served["company"], employers.index, employers.lists),
            needs_sponsorship=employers.needs,
        )
    # Only a job about to be called a good one: bronze is no advice to hurry (T544).
    worth = [pid for pid, reason in reasons.items() if TIER_OF[reason] in (Tier.GOLD, Tier.SILVER)]
    same_employer = partial(board_employer, index=employers.index, lists=employers.lists)
    for pid in rejected_by_own_ad(conn, worth, same_employer):
        reasons[pid] = TierReason.OWN_AD_REJECTED
    for served in served_rows:
        if (reason := reasons.get(served["posting_id"])) is not None:
            served["job_tier"] = {"tier": TIER_OF[reason].value, "reason": reason.value}


def _rejected(row: QueueRow) -> bool:
    """Drained to `_ineligible`: the rules' verdict is `ineligible` and the posting is not closed.

    ONE predicate for both readers — `queue_payload`'s `ineligible` count and `rejected_payload`'s
    list — so the band's figure and the page it links to can never name different leads. Closed
    outranks it, as `_wanted_location` ranks the drains on disk.
    """
    return not row.closed and row.verdict == "ineligible"


def rejected_payload(conn: Connection, ctx: ApiContext) -> dict[str, Any]:
    """`GET /api/rejected`: every delivered lead the rules rejected, which the queue only counts.

    A READ of the `_ineligible` drain, so a reader can spot a false reject — the rejection itself
    is on each lead's detail (`GET /api/queue/<id>`, whose requirement rows quote the span). The
    same exclusions as the queue (applied, skipped, reported), from the same reader, so this list
    and the queue's `ineligible` cell are one set.

    Leads the final gate judged `eligible` come first: the rules and the gate disagreeing is the
    strongest sign a rejection is wrong. Otherwise `delivered_unapplied`'s newest-first order.
    """
    # A manual lead outranks `ineligible` (`_wanted_location`), so it is listed as manual, not here.
    excluded = (
        set(skipped_job_ids(conn)) | set(reported_job_ids(conn)) | set(manual_job_ids(conn))
        | set(owner_holds(conn))
    )
    disputed = disputed_job_ids(conn)
    rows = [row for row in delivered_unapplied(conn, skipped=excluded) if _rejected(row)]
    rows.sort(key=lambda row: row.judge_verdict != "eligible")
    return {
        "rows": [
            {
                "posting_id": row.posting_id,
                "job_id": row.job_id,
                "title": row.title,
                "company": row.company,
                "provider": row.provider,
                "location": row.location,
                "remote_policy": row.remote_policy,
                "posted_days": row.posted_days,
                "first_seen": _iso_utc(row.first_seen),
                "apply_url": row.apply_url,
                "delivered_run_id": row.delivered_run_id,
                "judge_verdict": row.judge_verdict,
                "pdf_available": _pdf_path(row.pdf_uri, ctx.out_root) is not None,
                "disputed": row.job_id in disputed,
            }
            for row in rows
        ],
        "counts": {
            "total": len(rows),
            "gate_eligible": sum(1 for row in rows if row.judge_verdict == "eligible"),
            "disputed": sum(1 for row in rows if row.job_id in disputed),
        },
    }


WAITING_PREFIX = "waiting-"


def waiting_payload(conn: Connection, ctx: ApiContext) -> dict[str, Any]:
    """`GET /api/waiting` (T489): the older jobs a judge has cleared that no run has delivered yet,
    best match first.

    The newest full run stored which jobs wait and in what order; the store says which of them still
    do: open, never delivered, and not decided by the owner. A job found in the last `RECENT_DAYS`
    days is left out, because the next runs deliver those first. `available` is false before the
    first run that stored a list, which is not the same as an empty one.
    """
    run_id, report = _newest_report(ctx, WAITING_PREFIX)
    if report is None:
        return {"available": False, "run_id": None, "rows": []}
    ids = [int(posting_id) for posting_id in report["posting_ids"]]
    now = utcnow()
    decided = (
        set(applied_job_ids(conn)) | set(skipped_job_ids(conn)) | set(reported_job_ids(conn))
        | set(manual_job_ids(conn)) | set(owner_holds(conn))
    )
    built = select(job_dispositions.c.job_id).where(job_dispositions.c.disposition == "built")
    standing: dict[int, dict[str, Any]] = {}
    for chunk in id_chunks(ids):
        for row in conn.execute(
            select(
                postings.c.id, postings.c.job_id, postings.c.title, postings.c.locations_json,
                postings.c.first_seen_at, postings.c.posted_at,
                effective_apply_url().label("apply_url"), companies.c.name.label("company"),
            )
            .join(companies, postings.c.company_id == companies.c.id)
            .where(
                postings.c.id.in_(chunk),
                postings.c.status == "open",
                postings.c.first_seen_at < now - timedelta(days=RECENT_DAYS),
                postings.c.job_id.not_in(built),
            )
        ):
            if row.job_id in decided:
                continue
            standing[int(row.id)] = {
                "posting_id": int(row.id),
                "title": row.title,
                "company": row.company,
                "location": ", ".join(str(place) for place in row.locations_json or []) or None,
                "found_days": (now - row.first_seen_at).days,
                "posted_days": (
                    None if row.posted_at is None else max(0, (now - row.posted_at).days)
                ),
                "apply_url": row.apply_url,
            }
    return {
        "available": True,
        "run_id": run_id,
        "rows": [standing[posting_id] for posting_id in ids if posting_id in standing],
    }


def detail_payload(
    conn: Connection,
    ctx: ApiContext,
    posting_id: int,
    *,
    past_limit: Callable[[], Collection[int]] | None = None,
) -> dict[str, Any] | None:
    """`GET /api/queue/<id>`: one lead in full, or None when nothing was ever delivered for it.

    A posting with **no current version** returns the detail with `jd_body: null` rather than
    raising. The two existing callers disagree here (`eligibility/audit.py` tolerates,
    `projection/posting.py` raises) and the API picks tolerate and says so, because a detail
    request that raised would take a whole page down over one missing row.
    """
    detail = queue_detail(conn, posting_id, past_limit=past_limit)
    if detail is None:
        return None
    facts = _live_facts(conn, ctx.settings, [detail.row])[detail.row.posting_id]
    # The same prefix scan the queue uses. `queue_detail` is deliberately not filtered by
    # applied or skipped, and neither is this: the pane is the only surface that can still
    # show the follow-up on a lead that has left the list.
    follow_up = followup_job_dates(conn).get(detail.row.job_id)
    row_json = _row_json(
        detail.row,
        facts,
        ctx,
        follow_up,
        applied_identical_jds(conn).get(detail.row.posting_id, []),
        recent_applications_by_company(conn, utcnow()).get(detail.row.company_id, []),
        _freshness(conn, [detail.row])[detail.row.posting_id],
    )
    _attach_sponsor_seen(_employers(conn, ctx), [row_json])
    return {
        "row": row_json,
        "jd_body": detail.jd_body,
        "requirements": _requirements_json(detail, facts),
        "board_target": detail.board_target,
    }


def _unique_locations(locations: Sequence[str]) -> list[str]:
    """The posting's places, de-duplicated case-insensitively on the trimmed entry, in the order
    the posting named them.

    `QueueRow.locations` is the SAME list the store joined into `QueueRow.location`, so this reads
    the list and never re-splits the joined string — splitting it would turn "Austin, TX" into two
    places. De-duplication is at the ENTRY level for the same reason: the live store served one
    list joined twice ("Austin, Texas, United States; …; …, Austin, Bozeman, …"), which is a
    duplicate ENTRY, not a duplicate word.
    """
    seen: set[str] = set()
    unique: list[str] = []
    # An entry can itself be a semicolon-joined list: the live store holds "Austin, Texas, United
    # States; Bozeman, Montana, United States; …" as ONE entry beside "Austin", "Bozeman", …, so
    # without this split the primary location is the whole dump. A semicolon is never part of a
    # place name the way a comma is, so splitting on it loses nothing.
    for entry in (piece for raw in locations for piece in raw.split(";")):
        trimmed = entry.strip()
        key = trimmed.casefold()
        if not trimmed or key in seen:
            continue
        seen.add(key)
        unique.append(trimmed)
    return unique


def _row_json(
    row: QueueRow,
    facts: LiveFacts,
    ctx: ApiContext,
    follow_up: str | None,
    twins: Sequence[AppliedTwin],
    recent: Sequence[RecentApplication],
    freshness: dict[str, Any],
) -> dict[str, Any]:
    """One `QueueRow` as the frontend's `QueueRow` interface.

    `coverage` is the fraction and nothing else. The covered/missing term LISTS are not here: the
    only place the client renders them is the detail pane, which reads them from
    `_requirements_json`, so a second copy on every row of every render was built and dropped.

    `thin_jd` is `fraction is None`, which is true both for a JD carrying no recognised
    requirement at all and for a store with no master résumé to measure against. Both are
    literally "no coverage fraction could be computed", which is what the badge says.

    `location` is the PRIMARY location — the first entry of `locations` — and not the store's
    joined display string. The full de-duplicated list travels beside it as `locations` so the
    client can render "+N" and the rest in a tooltip rather than a wall of text in a table cell.

    `review_reason` is on EVERY row rather than only on the review list, because `detail_payload`
    serializes one row with no list around it — a field that existed only inside `review` would be
    absent exactly where the pane has to explain why the lead is held.

    `judge_verdict` is the FINAL GATE's own verdict, verbatim, and it is a SECOND opinion beside
    `verdict` rather than a component of it. The store has carried it since T42 and `classify`
    below has read it since D-489, but nothing emitted it — so a lead the gate read as `uncertain`
    rendered identically to one it cleared, and the strongest signal in the system was the one
    signal the page could not show. It is `None` where no gate row exists under this identity,
    which is "the gate has not spoken" and never "the gate cleared it": the two are folded
    together only by an implementation that reports the absence as an eligible.
    """
    fraction = None if facts.coverage is None else facts.coverage.fraction
    off_target = facts.role == "out_of_field"
    # The SAME call the two lists above are split by, so this row's reason and the list it was
    # sorted into are ONE decision rather than two that agree today. `None` on an apply-lane row
    # by construction — a reason comes back only with `REVIEW_DIR` — and `None` on a CLOSED one
    # for the same reason: `_closed` is not a review reason, it is the lead being gone, and the
    # page renders that from `status` below. This call used to omit `posting_closed`, so the pane
    # published the reason a closed lead WOULD have had were it live, which is a hold the folder
    # tree disagrees with on the one surface where the reader decides whether to apply (T109).
    held = lane_decision(row).reason
    # T401: the jobs `company_recent_applications` leaves out, the lead's own and its twins'.
    not_another = {row.job_id, *(twin.job_id for twin in twins)}
    pdf = _pdf_path(row.pdf_uri, ctx.out_root)
    locations = _unique_locations(row.locations)
    return {
        "posting_id": row.posting_id,
        "job_id": row.job_id,
        "title": row.title,
        "company": row.company,
        # The ATS the posting SITS ON, straight from `companies.provider`. Never re-derived here
        # from `apply_url`: the job-apps lane writes the employer's own apply URL, so a host
        # classifier reads a lane copy as the employer's board and would answer the wrong
        # question — which is the whole reason the field is carried out of the store.
        "provider": row.provider,
        "location": locations[0] if locations else None,
        "locations": locations,
        "remote_policy": row.remote_policy,
        "posted_days": row.posted_days,
        # The page counts `posted_days` on from this while its tab stays open (T457).
        "posted_at": _iso_utc(row.posted_at),
        "first_seen": _iso_utc(row.first_seen),
        "status": row.status,
        "verdict": row.verdict,
        # The years bar the current evaluation found required and unmet, or None when there is
        # none. A row fact for display, never a ranking or lane input.
        "years_asked": row.requirement_flags.years_asked,
        # How many requirements the detail lists as met, and how many as anything else, from the
        # same evaluation. None when nothing current has read the job. For a filter over the list.
        "checks": (
            None
            if row.checks is None
            else dict(zip(("met", "open"), row.checks, strict=True))
        ),
        # A filter's label read off the title. Empty: the title names no kind of work.
        "kinds": facts.kinds,
        # The range the job lists, never converted. None is "no range found", not "unpaid".
        "pay": None if facts.pay is None else facts.pay._asdict(),
        # Beside `verdict`, never merged into it: the rules engine and the final gate are two
        # engines and the page has to be able to say which one said what.
        "judge_verdict": row.judge_verdict,
        # The gate's separate seniority reading, as the boolean the row's badge is keyed on.
        # `classify` has read it since D-504; the wire never carried it, so the badge was dead.
        "judge_seniority_above_band": row.judge_seniority_fit == "no",
        # T430. The owner said this job is not above their level, which is why neither seniority
        # reading holds it. The page offers the way back from here.
        "marked_not_senior": row.marked_not_senior,
        # T91. The QUOTED question from the Greenhouse application form that holds this lead, so
        # the `form_question_hard_stop` chip can show the requirement itself rather than only
        # naming it. It is routed to the badge's tooltip exactly as `off_target_reason` is on a
        # `role_vetoed` row, and for the same reason: this reason names a requirement the JD does
        # not state, so a chip that could not quote the form would send the reader to a JD that
        # says nothing about it. `None` on every lead the gate does not hold.
        "form_question": row.form_question_hit,
        # T92. The provider's own `employmentType`, routed to the badge tooltip exactly as
        # `form_question` above is and for the identical reason: this reason names something the
        # JD does not state, so a chip that could not quote the field would send the reader to a
        # description that never mentions it. `None` on every lead the gate does not hold.
        "provider_employment_type": row.provider_employment_type,
        # T451. The employer's limit in the job's own words. On every lead that states one, held or
        # not: a kept lead uses one of the places, so the owner has to see it before applying.
        # T563: and then the owner's own cap, where the employer list states one.
        "application_limit": " ".join(
            text
            for text in (
                None if row.application_limit is None else row.application_limit.quote,
                row.employer_cap,
            )
            if text is not None
        ) or None,
        "apply_url": row.apply_url,
        "delivered_run_id": row.delivered_run_id,
        "tex_uri": row.tex_uri,
        "pdf_uri": row.pdf_uri,
        "target_flag": row.target_flag,
        "thin_jd": fraction is None,
        "off_target": off_target,
        "off_target_reason": facts.role_reason if off_target else None,
        "review_reason": held,
        "pdf_available": pdf is not None,
        "score": facts.score,
        "why": facts.why,
        "coverage": fraction,
        # Keyed on the canonical `job_id`, exactly as skip, report and applied are, so a
        # follow-up survives its posting being revised, closed or regrouped. `None` is "no
        # follow-up pinned" and is never a date the client has to interpret.
        "follow_up": follow_up,
        # T125. Postings at the SAME company with a byte-identical current body, on ANOTHER job
        # the owner already applied to. `[]` when there are none, never absent. Annotation only:
        # a repost under a new id can be a new opening, so nothing here hides or re-ranks it.
        "applied_identical_jd": [
            {
                "posting_id": twin.posting_id,
                "title": twin.title,
                "location": next(iter(_unique_locations(twin.locations)), None),
                "applied_at": _iso_utc(twin.applied_at),
            }
            for twin in twins
        ],
        # T401. The OTHER jobs at this employer applied to in the last 30 days, most recent first.
        # A neutral note, never a hold (D-731). The lead's own job is not "another role", and a
        # twin above is already named there, so both are left out. `[]` when none, never absent.
        "company_recent_applications": [
            {
                "job_id": entry.job_id,
                "title": entry.title,
                "applied_at": _iso_utc(entry.applied_at),
                "status": entry.status,
            }
            for entry in recent
            if entry.job_id not in not_another
        ],
        # T402. Facts about the posting's dates, never ranking or verdict input (D-745).
        "freshness": freshness,
    }


def _freshness(conn: Connection, rows: Sequence[QueueRow]) -> dict[int, dict[str, Any]]:
    """posting id -> its freshness cues (T402): the days the first sighting precedes a reset
    employer date (None when not a reset, or the provider's date is not a publish date), its
    reopen count, and when the earlier posting it re-posts closed (None when none)."""
    reopened = reopen_counts(conn, (row.posting_id for row in rows))
    # A repost needs a board scanned whole: on one nothing enumerates (a lane's find), absence
    # from a search is not the posting being gone.
    reposted = earlier_closures(
        conn,
        (
            RepostProbe(
                row.posting_id, row.company_id, row.provider, row.normalized_title, row.first_seen
            )
            for row in rows
            if row.status != STATUS_UNVERIFIABLE
        ),
    )
    return {
        row.posting_id: {
            "employer_date_reset_days": restamped_days(
                row.provider, row.posted_at, row.first_seen
            ),
            "reopened": reopened.get(row.posting_id, 0),
            "reposted_after_close": _iso_utc(reposted.get(row.posting_id)),
        }
        for row in rows
    }


def _requirements_json(detail: QueueDetail, facts: LiveFacts) -> list[dict[str, Any]]:
    """The audit's requirement rows, plus the coverage terms, as one list.

    Two different questions share one shape here on purpose, and the `rule` field is what tells
    them apart: a row carrying a `rule` is eligibility evidence (which rule disposed of which
    requirement, against which profile field, quoting which span of the FROZEN version), and a row
    without one is a résumé-coverage term. `covered` therefore means "met" for the first kind and
    "present in the master résumé" for the second.

    `profile_field` is the locator the resolver recorded (`{"field": "facts.<name>"}`), taken from
    the first support row. A requirement with no support has no field to name and gets `None`
    rather than a guess.
    """
    entries: list[dict[str, Any]] = []
    for req in detail.requirements:
        entries.append(
            {
                "requirement": req.label,
                "covered": req.disposition == "met",
                "rule": req.rule_id,
                "disposition": req.disposition,
                "profile_field": next(
                    (
                        str(sup.profile_locator["field"])
                        for sup in req.support
                        if "field" in sup.profile_locator
                    ),
                    None,
                ),
                # Sliced from the immutable `posting_versions.body_text` by `load_audit`, so it
                # is rendered as text by the client and never as markup.
                "quote": req.quote or None,
                # In characters of the judged body: which of two identical phrases the rule read.
                "quote_start": req.quote_start,
                "rationale": req.rationale,
            }
        )
    if facts.coverage is not None:
        for term in facts.coverage.covered:
            entries.append(_coverage_entry(term, covered=True))
        for term in facts.coverage.missing:
            entries.append(_coverage_entry(term, covered=False))
    return entries


def _coverage_entry(term: str, *, covered: bool) -> dict[str, Any]:
    return {
        "requirement": term,
        "covered": covered,
        "rule": None,
        "disposition": None,
        "profile_field": None,
        "quote": None,
        "rationale": None,
    }


def _counts(
    conn: Connection,
    rows: Sequence[QueueRow],
    *,
    ineligible: int = 0,
    review: int = 0,
    closed: int = 0,
    lane_copy: int = 0,
    manual: int = 0,
    held: int = 0,
    follow_ups: dict[int, str] | None = None,
) -> dict[str, Any]:
    """The status band. `uncertain` is its own bucket and is NEVER summed into `eligible`.

    `rows` here is the APPLY lane, so `in_queue` counts what is blindly appliable; `review` and
    `ineligible` are passed in because neither is in `rows` and both would otherwise be an
    unexplained remainder between `in_queue` and the delivered set.

    That is the same rule the repository applies to every other report: an abstain is never folded
    into either neighbour, and a page is a report. `eligible` is the affirmatively-eligible count
    and is the headline yield; a row whose verdict is `None` (nothing evaluated) is in neither.

    `applied_ever`, not applied-today. With zero applications ever recorded the two are
    indistinguishable, and only the second says whether the tool works.

    The three `judge_*` cells are the FINAL GATE's reading of the same apply lane, counted the way
    `eligible` and `uncertain` are and kept apart for the same reason. `judge_unjudged` is
    `judge_verdict is None` exactly — "the gate has not spoken" — and is never a catch-all: a lead
    the gate called `ineligible` is in NONE of the three, the same way a lead with no rules verdict
    is in neither `eligible` nor `uncertain`. It is deliberately not given a fourth cell here
    (there is 1 such lead in the standing lane); folding it into any of the three would assert a
    verdict the gate did not give.
    """
    last = _last_finished_run(conn)
    today = local_today().isoformat()
    # Over `rows` — the APPLY lane — and never over every stored follow-up, for the reason
    # `eligible` and the three `judge_*` cells are: a count over the whole `app_state` namespace
    # would include leads already applied to, which are not rows at all, and this figure would
    # then describe a set the page never shows.
    #
    # It is NOT the number of rows clicking the facet shows. The frontend's facet is a row
    # predicate, so it reaches the review lane too (`StatusBand.QUEUE_FACETS`) — the same
    # asymmetry the verdict and `judge_*` cells already have. The cell answers "how much of the
    # apply lane is due"; the filter answers "show me everything that is due".
    due = {} if follow_ups is None else follow_ups
    return {
        "in_queue": len(rows),
        "eligible": sum(1 for row in rows if row.verdict == "eligible"),
        "uncertain": sum(1 for row in rows if row.verdict == "uncertain"),
        # The final gate's own three, from the SAME `rows` and never folded into each other or
        # into the two above: a rules `eligible` the gate read as `uncertain` is counted once in
        # each column, which is the whole point of showing both.
        "judge_eligible": sum(1 for row in rows if row.judge_verdict == "eligible"),
        "judge_uncertain": sum(1 for row in rows if row.judge_verdict == "uncertain"),
        "judge_unjudged": sum(1 for row in rows if row.judge_verdict is None),
        # Its OWN cell, never folded into either neighbour and never left as an unexplained
        # remainder. `in_queue` counts the work list, which excludes these, so the band now
        # reconciles: in_queue == eligible + uncertain + (rows with no verdict yet).
        "ineligible": ineligible,
        # Held for a look, not rejected and not blind-appliable. Its own cell for the same reason
        # `ineligible` has one: `in_queue` counts the apply lane, so without this the difference
        # between the apply lane and the delivered set is an unexplained remainder.
        "review": review,
        # Its own cell for the third time, and for the same reason: `in_queue` counts the apply
        # lane, which excludes these, so without a cell of their own the closed leads are an
        # unexplained remainder between the apply lane and the delivered set. They are also not
        # `ineligible` — nothing judged them, the employer took the requisition down.
        "closed": closed,
        # A deferred lane or requisition copy (D-655): out of both lists because its
        # folder is in `_lane_copy`, and counted so the band still reconciles with the delivered
        # set.
        "lane_copy": lane_copy,
        # The apply-by-hand list, counted for the same reconciling reason as `review`.
        "manual": manual,
        "held": held,
        "applied_ever": len(applied_job_ids(conn)),
        "skipped": len(skipped_job_ids(conn)),
        # Its own cell, never folded into `skipped`: a report is a distinct signal ("this looks
        # wrongly-eligible, investigate"), not a disinterest. Excluded from `rows`, so without a
        # cell of its own it would be an unexplained remainder against the delivered set.
        "reported": len(reported_job_ids(conn)),
        # `<=`, never `==`: a date that slipped past unread is the one the owner most needs
        # counted. ISO-8601 dates compare lexicographically exactly as they compare
        # chronologically, so this needs no parse per row.
        "follow_up_due": sum(
            1 for row in rows if (on := due.get(row.job_id)) is not None and on <= today
        ),
        "delivered_last_run": (
            # The retained delivery cohort, not its surviving queue rows: a later maintenance
            # render can replace a row's delivered_run_id without undoing the daily delivery.
            0 if last is None else count_tailored_artifacts(conn, int(last.id)).rows
        ),
        "last_run_finished": (None if last is None else _iso_utc(last.finished_at)),
    }


def _last_finished_run(conn: Connection) -> Row[Any] | None:
    return conn.execute(
        select(runs).where(
            runs.c.finished_at.is_not(None), runs.c.incremental.is_(False), run_kind() == "delivery"
        ).order_by(runs.c.id.desc()).limit(1)
    ).one_or_none()


# ------------------------------------------------------------------------ live score and coverage


#: The entry tier the readings beside it were made with, and (title, body digest) -> `says_entry`,
#: `asks_for_a_year`. Both read one ad and the tier, nothing else, and took a quarter of each build
#: of the job list. One value, so that a request never adds a reading to another tier's.
_ENTRY_READINGS: tuple[FieldTier, dict[tuple[str, str], tuple[bool, bool]]] | None = None


def _entry_reader(tier: FieldTier | None) -> Callable[[str, str], tuple[bool | None, bool]]:
    """`says_entry` and `asks_for_a_year` of a (title, body) under `tier`, each ad read once."""
    global _ENTRY_READINGS
    if tier is None:
        return lambda title, body: (None, False)
    held = _ENTRY_READINGS
    if held is None or held[0] != tier or len(held[1]) >= TERM_CACHE_MAX:
        held = _ENTRY_READINGS = (tier, {})
    known = held[1]

    def read(title: str, body: str) -> tuple[bool, bool]:
        key = (title, text_digest(body))
        if (reading := known.get(key)) is None:
            reading = (says_entry(title, body, tier), asks_for_a_year(title, body, tier))
            known[key] = reading
        return reading

    return read


def _live_facts(
    conn: Connection, settings: Settings, rows: Sequence[QueueRow]
) -> dict[int, LiveFacts]:
    """Recompute score, why, coverage and the role verdict for every row, once per request.

    The taxonomy, the master résumé and the profile are each loaded ONE time for the whole set.
    The queue holds hundreds of leads and this runs on every render, so a per-row load would be
    hundreds of file reads and hundreds of `IN`-list statements.

    The per-body parse behind `coverage` is memoized in `_TERM_CACHE` across requests, which is
    where the render's cost actually was. The memo's identity is built once here for the same
    reason everything else on this path is loaded once: it is a per-request constant.
    """
    if not rows:
        return {}
    now = utcnow()
    taxonomy = _taxonomy(settings.config_dir)
    role_taxonomy = load_role_taxonomy(settings.config_dir)
    resume_skills = _resume_skills(settings.config_dir, taxonomy)
    work = work_kinds(role_taxonomy)
    taxonomy_version = "" if taxonomy is None else taxonomy.version
    identity: CacheIdentity = (
        str(settings.data_dir),
        taxonomy_version,
        _resume_digest(resume_skills),
    )
    profile_row = get_profile(conn)
    entry_tier = (
        None if profile_row is None else load_entry_tier(settings.config_dir, profile_row)
    )
    profile = None if profile_row is None else profile_view_from_row(profile_row, entry_tier)
    posting_ids = [row.posting_id for row in rows]
    inputs = _posting_inputs(conn, posting_ids, taxonomy_version)
    versions = current_posting_versions(conn, posting_ids)
    read_entry = _entry_reader(entry_tier)

    facts: dict[int, LiveFacts] = {}
    for row in rows:
        role, role_reason = taxonomy_role_verdict(row.title, role_taxonomy)
        score: float | None = None
        why: str | None = None
        source = inputs.get(row.posting_id)
        if profile is not None and source is not None:
            scored = score_posting(
                profile,
                set((source.extraction or {}).get("skills", [])),
                str(source.title),
                source.posted_at,
                list(source.locations_json or []),
                str(source.remote_policy),
                settings.weights,
                now,
                settings.recency_half_life_days,
                settings.zero_skill_coverage_prior,
                generic_title_tokens=generic_title_tokens_for(declared_field(role_taxonomy)),
            )
            score = scored.total
            why = why_summary(scored, source.posted_at, now)
        version = versions.get(row.posting_id)
        filed = (
            None
            if source is None
            else pay_in_columns(
                source.salary_min, source.salary_max, source.salary_currency, source.salary_period
            )
        )
        body = "" if version is None else version.body_text
        entry, a_year = read_entry(row.title, body)
        facts[row.posting_id] = LiveFacts(
            score=score,
            why=why,
            coverage=(
                None
                if taxonomy is None or resume_skills is None or version is None
                else _coverage(version, taxonomy, resume_skills, identity)
            ),
            role=role,
            role_reason=role_reason,
            tier=rank_tier(
                role=role,
                title=row.title,
                decided_eligible="eligible" in (row.verdict, row.judge_verdict),
                uncertain=row.verdict == "uncertain",
                entry_tier=entry_tier,
                # Asked of the body only when the title could not decide it, as the ranker does.
                entry_body_marked=(
                    entry_tier is not None
                    and version is not None
                    and role == "in_field"
                    and not entry_tier.has_entry_marker(row.title)
                    and not entry_tier.has_entry_veto(row.title)
                    and entry_tier.has_entry_body_marker(version.body_text)
                ),
                unread_entry_cleared=(
                    unread_entry_title(role, row.title, entry_tier, declared_field(role_taxonomy))
                    and cut_group(row.judge_verdict, row.judge_seniority_fit) != REST
                ),
            ),
            kinds=kinds_named(row.title, work),
            says_entry=entry,
            asks_for_a_year=a_year,
            pay=filed or (None if version is None else pay_in_text(version.body_text)),
        )
    return facts


def _posting_inputs(
    conn: Connection, posting_ids: Sequence[int], taxonomy_version: str
) -> dict[int, Row[Any]]:
    """The ranker's inputs for each posting, with its taxonomy extraction where one exists.

    Not reconstructed from `QueueRow`: that carries `posted_days` and a joined location string,
    both of which are presentation, and scoring off them would price recency to whole days and
    location fit against a re-split string. The columns the ranker actually reads are read.

    The extraction join is OUTER and is gated on the posting's CURRENT `content_hash`, exactly as
    every other reader gates it, so a stale extraction from a superseded body is not used. A
    posting with no usable extraction scores through the ranker's own zero-skill prior.

    Chunked by `id_chunks`, and `dict.update` is the correct merge because the chunked column is
    the key of the result — no aggregate crosses a chunk boundary.
    """
    resolved: dict[int, Row[Any]] = {}
    for chunk in id_chunks(list(posting_ids)):
        stmt = (
            select(
                postings.c.id,
                postings.c.title,
                postings.c.posted_at,
                postings.c.locations_json,
                postings.c.remote_policy,
                postings.c.salary_min,
                postings.c.salary_max,
                postings.c.salary_currency,
                postings.c.salary_period,
                extractions.c.json.label("extraction"),
            )
            .outerjoin(
                extractions,
                and_(
                    extractions.c.posting_id == postings.c.id,
                    extractions.c.content_hash == postings.c.content_hash,
                    extractions.c.kind == TAXONOMY_KIND,
                    extractions.c.engine_version == taxonomy_version,
                ),
            )
            .where(postings.c.id.in_(chunk))
        )
        resolved.update({int(row.id): row for row in conn.execute(stmt).all()})
    return resolved


def _taxonomy(config_dir: Path) -> Taxonomy | None:
    """The taxonomy, or None when it cannot be loaded. A broken override costs the score and
    coverage columns, not the page."""
    try:
        return load_taxonomy(config_dir)
    except (TaxonomyError, OSError):
        return None


def _resume_skills(config_dir: Path, taxonomy: Taxonomy | None) -> frozenset[str] | None:
    """The MASTER résumé's canonical skills — the anti-echo denominator, never the tailored
    output — or None when there is no readable master résumé.

    None rather than an empty set: an empty set would compute a real-looking 0.00 coverage for
    every lead, and "your résumé covers none of this" is a very different claim from "there is no
    résumé here to measure".
    """
    if taxonomy is None:
        return None
    try:
        return resume_fact_skills(load_resume(config_dir / RESUME_FILENAME), taxonomy)
    except (ResumeLoadError, OSError):
        return None


def _resume_digest(resume_skills: frozenset[str] | None) -> str:
    """A stable fingerprint of the master résumé, as the coverage path actually consumes it.

    Over the canonical skill SET rather than the file's bytes, for two reasons. It is already
    loaded once per request, so no second read of `resume.yaml` is needed; and it is the exact
    résumé-side input to `coverage_report`, so two files that differ only in wording the taxonomy
    does not recognise cannot produce a different fingerprint — a reformatted résumé does not throw
    away a cache whose contents provably cannot change because of it.
    """
    return hashlib.sha256("\n".join(sorted(resume_skills or ())).encode("utf-8")).hexdigest()


class _TermCache:
    """In-process LRU memo of `requirement_terms`, keyed on `posting_version_id`.

    `GET /api/queue` re-parses every delivered JD body on every render. Measured against the live
    corpus that is ~3.6 ms per body over a queue of several hundred, so about two seconds of a page
    the owner opens daily, rising with the corpus. It is also *the same answer every time*:
    `posting_versions` is append-only, enforced by the `posting_versions_no_update` /
    `posting_versions_no_delete` triggers, so a given `posting_version_id` can never change its
    `body_text` and the parse of that body into canonical terms is a pure function of the id.

    The two inputs that CAN move — the taxonomy and the master résumé — are the cache's *identity*
    and not part of any entry's key. When either changes the whole memo is dropped, so a render can
    never mix terms parsed under two taxonomies. Keying each entry on all three instead would leave
    the superseded generation resident until eviction pushed it out, which is the same leak in
    slower motion.

    Only the PARSE is memoized, never the `CoverageReport`: the résumé side is a cheap set
    intersection, and caching the finished report would tie a lead's numbers to the résumé that
    happened to be on disk when its body was first seen.

    Locked because `ReviewServer` is a `ThreadingHTTPServer` and this is shared mutable state — two
    tabs, or one page's queue and detail requests, land here concurrently. `requirement_terms` runs
    OUTSIDE the lock so a slow parse never serializes the other threads; the cost is that two
    threads racing on one id may both parse it, which is a duplicate computation and not a wrong
    answer. The store re-checks the identity because the generation may have rolled while the parse
    was running, and a value parsed under the old taxonomy must not land in the new generation.
    """

    def __init__(self, max_entries: int = TERM_CACHE_MAX) -> None:
        self._max = max_entries
        self._lock = threading.Lock()
        self._identity: CacheIdentity | None = None
        self._entries: OrderedDict[int, tuple[frozenset[str], str]] = OrderedDict()

    def clear(self) -> None:
        """Drop every entry and the identity they were parsed under."""
        with self._lock:
            self._identity = None
            self._entries.clear()

    def terms(
        self, identity: CacheIdentity, taxonomy: Taxonomy, version: CurrentVersion
    ) -> tuple[frozenset[str], str]:
        with self._lock:
            if identity != self._identity:
                self._identity = identity
                self._entries.clear()
            hit = self._entries.get(version.posting_version_id)
            if hit is not None:
                self._entries.move_to_end(version.posting_version_id)
                return hit
        computed = requirement_terms(version.body_text, taxonomy)
        with self._lock:
            if identity == self._identity:
                self._entries[version.posting_version_id] = computed
                while len(self._entries) > self._max:
                    self._entries.popitem(last=False)
        return computed

    def terms_many(
        self, identity: CacheIdentity, taxonomy: Taxonomy, versions: Sequence[CurrentVersion]
    ) -> dict[int, tuple[frozenset[str], str]]:
        """`terms` for many versions, keyed by `posting_version_id`, with the misses parsed in
        one batch (`_parse_bodies`). The same identity and store rules as `terms`."""
        found: dict[int, tuple[frozenset[str], str]] = {}
        misses: list[CurrentVersion] = []
        with self._lock:
            if identity != self._identity:
                self._identity = identity
                self._entries.clear()
            for version in versions:
                hit = self._entries.get(version.posting_version_id)
                if hit is None:
                    misses.append(version)
                else:
                    self._entries.move_to_end(version.posting_version_id)
                    found[version.posting_version_id] = hit
        parsed = _parse_bodies([version.body_text for version in misses], taxonomy)
        with self._lock:
            for version, computed in zip(misses, parsed, strict=True):
                found[version.posting_version_id] = computed
                if identity == self._identity:
                    self._entries[version.posting_version_id] = computed
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)
        return found


def _parse_workers() -> int:
    """CPUs this process may use: `os.process_cpu_count` (3.13+), else `os.cpu_count`."""
    count: int | None = getattr(os, "process_cpu_count", os.cpu_count)()
    return count or 1


def _parse_bodies(bodies: list[str], taxonomy: Taxonomy) -> list[tuple[frozenset[str], str]]:
    """`requirement_terms` over every body, in a process pool once there are enough of them.

    The parse is CPU-bound regex at about 2.4 ms a body, so `boardwatch gaps` over a 30-day
    window of ~5,600 delivered leads spent 12.5 s of its 13.8 s here, serially. Ten workers
    parsed the same 5,600 bodies in 2.3 s (2026-12-03, T383). Below `PARALLEL_PARSE_MIN` the
    pool's start-up costs more than it saves.
    """
    workers = _parse_workers()
    if len(bodies) < PARALLEL_PARSE_MIN or workers < 2:
        return [requirement_terms(body, taxonomy) for body in bodies]
    # `spawn` everywhere, not the platform default: Linux before 3.14 forks, and the web server
    # calls this from a request thread, where a fork can copy a lock another thread holds.
    spawn = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=workers, mp_context=spawn) as pool:
        return list(pool.map(
            requirement_terms, bodies, repeat(taxonomy),
            chunksize=max(1, len(bodies) // (workers * 4)),
        ))


#: One memo per process, shared by every request. Lives at module scope rather than on
#: `ApiContext` because that is rebuilt per launch and frozen, and a cache hanging off a
#: per-request value would never hit.
_TERM_CACHE = _TermCache()


def _coverage(
    version: CurrentVersion,
    taxonomy: Taxonomy,
    resume_skills: frozenset[str],
    identity: CacheIdentity,
) -> CoverageReport | None:
    """Keyword coverage for one JD, wrapped fail-safe exactly as `reports/tailor.py` wraps it: a
    measurement bug records `None` and never takes down the lead it was measuring."""
    try:
        jd_skills, denominator_source = _TERM_CACHE.terms(identity, taxonomy, version)
        return coverage_report(jd_skills, resume_skills, denominator_source)
    except Exception:  # noqa: BLE001 - a coverage-measurement bug must not drop a whole page
        return None


# ------------------------------------------------------------------------------------- skill gaps

#: The lane names `gaps_payload` reports, keyed by `lane_decision`'s drain directory.
GAP_LANES = {"": "apply", REVIEW_DIR: "review", CLOSED_DIR: "closed"}

#: How many example postings one term carries.
GAP_EXAMPLES = 3

#: The longest window `GET /api/gaps` serves. The panel reads two of them, and `TERM_CACHE_MAX`
#: is sized to hold both.
GAPS_MAX_DAYS = 30

#: A term is rising when its share grew by at least this many percentage points (T384)...
GAPS_RISING_POINTS = 10

#: ...and both windows had at least this many leads that named a recognized term.
GAPS_RISING_MIN_LEADS = 10


def gaps_payload(
    conn: Connection,
    ctx: ApiContext,
    *,
    days: int,
    lane: str = "all",
    now: datetime | None = None,
    until: datetime | None = None,
    past_limit: Callable[[], Collection[int]] | None = None,
) -> dict[str, Any]:
    """The requirement terms the delivered leads of the last `days` ask for, bucketed against the
    MASTER résumé (T383, D-732). `boardwatch gaps` and the web panel (T384) both read this.

    The population is every canonical job delivered in the window, applied or not, whose rules
    verdict is not `ineligible`; `lane` narrows it to `apply` or `review` (closed jobs only in
    `all`). Each term's share is over the leads whose JD named at least one recognized term.
    A lead whose JD named none is counted in `no_requirements`, and one whose body could not be
    measured in `unmeasured`; neither is ever a zero in the share.

    Buckets: `have` is covered by the master's bullets or skill groups (`coverage_report`'s
    numerator, so the anti-echo rule holds); `mentioned` is named elsewhere on the master;
    `gap` is absent. Only `mentioned` and `gap` terms are listed; `have` is counted.

    `until` ends the window: only deliveries strictly before it count (the panel's previous
    window, T384). `postings` names every example once, with what the panel links it by.
    `past_limit` answers for `past_application_limit`, for a caller that asks for two windows.
    """
    since = (now or utcnow()) - timedelta(days=days)
    payload: dict[str, Any] = {
        "window_days": days,
        "since": since.isoformat(),
        "lane": lane,
        "problem": None,
        "leads": 0,
        "lanes": dict.fromkeys(GAP_LANES.values(), 0),
        "measured": 0,
        "no_requirements": 0,
        "unmeasured": 0,
        "have_terms": 0,
        "terms": [],
        "postings": [],
    }
    taxonomy = _taxonomy(ctx.settings.config_dir)
    if taxonomy is None:
        payload["problem"] = "no_taxonomy"
        return payload
    try:
        master = load_resume(ctx.settings.config_dir / RESUME_FILENAME)
    except (ResumeLoadError, OSError):
        payload["problem"] = "no_resume"
        return payload
    facts = resume_fact_skills(master, taxonomy)
    prose = resume_prose_skills(master, taxonomy)
    identity: CacheIdentity = (
        str(ctx.settings.data_dir), taxonomy.version, _resume_digest(facts)
    )

    rows = [
        (row, GAP_LANES[lane_decision(row).lane])
        for row in delivered_unapplied(
            conn, skipped=set(), applied_too=True, delivered_since=to_naive_utc(since),
            delivered_before=None if until is None else to_naive_utc(until),
            past_limit=past_limit,
        )
        if row.verdict != "ineligible"
    ]
    rows = [(row, name) for row, name in rows if lane in ("all", name)]
    versions = current_posting_versions(conn, [row.posting_id for row, _ in rows])
    parsed = _TERM_CACHE.terms_many(identity, taxonomy, list(versions.values()))

    asked: dict[str, dict[str, Any]] = {}
    have: set[str] = set()
    for row, name in rows:
        payload["lanes"][name] += 1
        version = versions.get(row.posting_id)
        if version is None:
            payload["unmeasured"] += 1
            continue
        jd_terms, source = parsed[version.posting_version_id]
        report = coverage_report(jd_terms, facts, source)
        if report.fraction is None:
            payload["no_requirements"] += 1
            continue
        payload["measured"] += 1
        have.update(report.covered)
        for term in report.missing:
            entry = asked.setdefault(term, {
                "term": term,
                "bucket": "mentioned" if term in prose else "gap",
                "leads": 0,
                "lanes": set(),
                "sources": {},
                "examples": [],
            })
            entry["leads"] += 1
            entry["lanes"].add(name)
            entry["sources"][source] = entry["sources"].get(source, 0) + 1
            if len(entry["examples"]) < GAP_EXAMPLES:
                entry["examples"].append(row.posting_id)

    payload["leads"] = len(rows)
    payload["have_terms"] = len(have)
    measured = payload["measured"]
    payload["terms"] = [
        {**entry, "share": entry["leads"] / measured, "lanes": sorted(entry["lanes"])}
        for entry in sorted(asked.values(), key=lambda e: (-e["leads"], e["term"]))
    ]
    examples = {posting for entry in asked.values() for posting in entry["examples"]}
    payload["postings"] = [
        {"posting_id": row.posting_id, "title": row.title, "company": row.company,
         "url": row.apply_url}
        for row, _ in rows if row.posting_id in examples
    ]
    return payload


def rising_terms(current: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    """Which of `current`'s terms rose since `previous` (two `gaps_payload` windows, T384).

    A term rises when its share grew by at least `GAPS_RISING_POINTS` points and both windows
    have at least `GAPS_RISING_MIN_LEADS` measured leads (`measured`, the share's denominator).
    Shares, never counts: windows of unequal size are the normal case. The test is in integers
    (a/m1 - b/m0 >= p/100 as 100(a*m0 - b*m1) >= p*m1*m0), so exactly 10 points is rising,
    which a float subtraction can read as 9.999.... A term no previous lead asked for rose from 0.
    Nothing is persisted: both windows are read from the store each time.
    """
    m1, m0 = current["measured"], previous["measured"]
    comparable = min(m1, m0) >= GAPS_RISING_MIN_LEADS
    rising: list[dict[str, Any]] = []
    if comparable:
        before = {entry["term"]: entry["leads"] for entry in previous["terms"]}
        for entry in current["terms"]:
            a, b = entry["leads"], before.get(entry["term"], 0)
            if 100 * (a * m0 - b * m1) >= GAPS_RISING_POINTS * m1 * m0:
                rising.append({
                    "term": entry["term"], "bucket": entry["bucket"],
                    "leads": a, "share": a / m1, "previous_leads": b, "previous_share": b / m0,
                })
        rising.sort(key=lambda r: (r["previous_share"] - r["share"], r["term"]))
    return {
        "since": previous["since"],
        "leads": previous["leads"],
        "measured": m0,
        "comparable": comparable,
        "rising": rising,
    }


def gaps_panel_payload(
    conn: Connection, ctx: ApiContext, *, days: int, now: datetime | None = None
) -> dict[str, Any]:
    """`GET /api/gaps?days=` (T384): `gaps_payload` over [now - days, now], and under
    `comparison` what rose since [now - 2·days, now - days)."""
    now = now or utcnow()
    # Read off the whole standing list, so once for both windows, and only if one needs it.
    past_limit = cache(partial(past_application_limit, conn))
    current = gaps_payload(conn, ctx, days=days, now=now, past_limit=past_limit)
    edge = now - timedelta(days=days)
    previous = gaps_payload(
        conn, ctx, days=days, now=edge, until=edge, past_limit=past_limit
    )
    return {**current, "comparison": rising_terms(current, previous)}


# ------------------------------------------------------------------------------ the answers panel


def answers_payload(conn: Connection, ctx: ApiContext) -> dict[str, Any]:
    """`GET /api/answers`. Never logged, anywhere, by anything on this path.

    Every catalog field is present, holding `null` where nothing resolved. `AnswersPanel.missing`
    names those fields and is carried through too, but a field silently absent from the mapping
    would render as a row the panel simply does not have — and a missing row is invisible, while
    an empty one is visibly empty. `missing` stays beside them so a reader has the list as well.
    """
    panel = load_answers(config_dir=ctx.settings.config_dir, conn=conn)
    return {
        "identity": {name: panel.identity.get(name) for name in IDENTITY_FIELDS},
        "work_auth": {name: panel.work_auth.get(name) for name in WORK_AUTH_FIELDS},
        # `AnswersPanel.education` is one rendered line per entry, read from the authored résumé
        # and never retyped. The client renders each entry as labelled key/value rows, so each
        # line travels as a single named field rather than being split into guessed parts.
        "education": [{"education": line} for line in panel.education],
        "questions": [
            {"q": question.q, "a": question.a, "note": question.note}
            for question in panel.questions
        ],
        "missing": list(panel.missing),
    }


def form_questions_payload(conn: Connection, ctx: ApiContext) -> dict[str, Any]:
    """`GET /api/form-questions` (T312). Whether an answer exists, never the answer.

    Only each answered question's TEXT (`Question.q`) leaves `load_answers`; `a` and `note` are not
    read here, so no answer text can reach the payload. An unreadable `answers.yaml` is not "all
    unanswered": the bank is told `None` and its rows claim neither state.
    """
    try:
        panel = load_answers(config_dir=ctx.settings.config_dir, conn=conn)
        answered: list[str] | None = [question.q for question in panel.questions]
    except (AnswersError, ValueError):  # PyYAML raises ValueError on an impossible date
        answered = None
    return form_question_bank(
        conn, identity=current_identity(conn, ctx.settings), answered=answered
    )


def resolve_owner_name(conn: Connection | None, config_dir: Path) -> str:
    """The owner's name for the résumé filename, from their own data and never hardcoded.

    `answers.yaml`'s `identity.full_name` first, because it is the one place a name is a named
    field; then the authored résumé's header line, which `validate_master` already guarantees is
    non-blank when it loads at all. `FALLBACK_OWNER_NAME` is last so a first-run user with neither
    file still gets a working page with a generic filename.
    """
    try:
        panel: AnswersPanel = load_answers(config_dir=config_dir, conn=conn)
    except Exception:  # noqa: BLE001 - a malformed answers file must not block the whole app
        panel = AnswersPanel()
    named = panel.identity.get("full_name")
    if named:
        return named
    try:
        header, _education = load_shell(config_dir / RESUME_FILENAME)
    except ProjectionError:
        return FALLBACK_OWNER_NAME
    return header[0].strip() if header and header[0].strip() else FALLBACK_OWNER_NAME


# ------------------------------------------------------------------------------ applied history


def applied_payload(conn: Connection, ctx: ApiContext) -> dict[str, Any]:
    """`GET /api/applied`: every application the store holds, newest first, plus the counts band.

    Read-only, and the ONLY page that is: a lead leaves the queue when it is marked applied, so
    without this the 61 recorded applications were reachable only through `boardwatch track` or by
    reading the `_applied/` folder tree. The page answers a recruiter call — what, when, is the
    requisition still up, and which résumé went out.

    Deliberately not filtered to the applied statuses. `withdrawn` is what this page's own unmark
    writes, so hiding those rows would make the undo look like a delete.
    """
    rows = applied_rows(conn)
    # ONE prefix scan for the whole page, exactly as `queue_payload` does it, and resolved on
    # `job_id` because that is what the key holds. An applied lead keeps its follow-up — the store
    # was always right about that, and until now no surface said so.
    follow_ups = followup_job_dates(conn)
    # One clock read for the whole page, so a row and the band can never disagree about "quiet".
    now = utcnow()
    # T386: what each attempt's latest move into applied recorded as sent, in one statement.
    sent = latest_sent_by_application(conn)
    return {
        "rows": [
            _applied_json(row, ctx, follow_ups.get(row.job_id), now, sent.get(row.application_id))
            for row in rows
        ],
        "counts": _applied_counts(rows, follow_ups, now),
    }


def _applied_json(
    row: AppliedRow,
    ctx: ApiContext,
    follow_up: str | None,
    now: datetime,
    sent: dict[str, Any] | None,
) -> dict[str, Any]:
    """One application as the frontend's `AppliedRow` interface.

    `pdf_available` is `_pdf_path` — the same three checks `resolve_pdf` makes — so the page's
    "Open PDF" is offered exactly when `GET /api/pdf/<posting_id>` would serve it. The `_applied/`
    folder's own copy is deliberately NOT what is probed: the endpoint serves the canonical
    artifact under the applications root, and advertising a copy the endpoint does not read would
    be a button that can only fail.

    Both timestamps carry an explicit offset via `_iso_utc`; the store holds naive UTC and a
    browser reads a bare timestamp as local time.
    """
    return {
        # The stable key for the list. `job_id` is not one: a job can hold several attempts.
        "application_id": row.application_id,
        "job_id": row.job_id,
        "posting_id": row.posting_id,
        "company": row.company,
        "title": row.title,
        "location": row.location,
        "apply_url": row.apply_url,
        "status": row.status,
        "submitted_at": _iso_utc(row.submitted_at),
        "created_at": _iso_utc(row.created_at),
        "posting_status": row.posting_status,
        "closed_at": _iso_utc(row.closed_at),
        "pdf_available": _pdf_path(row.pdf_uri, ctx.out_root) is not None,
        "pdf_uri": row.pdf_uri,
        "source": row.source,
        # How the posting was DISCOVERED (the company's provider), which is a different quantity
        # from `source` above (who recorded the application). The page's pace split reads it.
        "provider": row.provider,
        # Whether the EXISTING unapply route would act on this attempt. Per row, because the
        # route is per job: it withdraws the job's latest attempt, so a page offering the control
        # on every row would promise a write it cannot make (see `AppliedRow.can_unmark`).
        "can_unmark": row.can_unmark,
        # The date pinned to this lead, resolved on `job_id` — so every attempt on one job carries
        # the same one, because the store holds one. Passed in rather than read per row: one scan
        # per request, like the queue's.
        "follow_up": follow_up,
        "last_activity_at": _iso_utc(row.last_activity_at),
        "quiet": _is_quiet(row, now),
        # T386. The three facts the row names from the record T385 wrote, or None when there is
        # none (absent, never "nothing was sent"). Whether the files still match is a hash of
        # two files per attempt, so it is read in the detail (`sent_check_payload`), not here.
        "sent": (
            None
            if sent is None
            else {
                "pdf_sha256": sent.get("pdf_sha256"),
                "persona": sent.get("persona"),
                "posting_version_id": sent.get("posting_version_id"),
            }
        ),
    }


def _is_quiet(row: AppliedRow, now: datetime) -> bool:
    """Still `applied`, and nothing logged on it for `QUIET_AFTER_DAYS`.

    Exactly `applied`, not every submitted status: an `interviewing` application is waiting on a
    process that has already answered, and `rejected` or `offer` are answers.
    """
    if row.status != "applied" or row.last_activity_at is None:
        return False
    return row.last_activity_at <= now - timedelta(days=QUIET_AFTER_DAYS)


def _applied_counts(
    rows: Sequence[AppliedRow], follow_ups: dict[int, str], now: datetime
) -> dict[str, Any]:
    """The applied page's band: the total, the whole status catalog, and applied-and-since-closed.

    `by_status` carries every member of the closed catalog every time, zeros included, so a 0 is a
    MEASUREMENT rather than a key the reader has to guess was absent. An out-of-catalog status is
    not minted as a seventh bucket — the column's CHECK constraint makes it unreachable, and a
    report that invented a bucket for it would hide a corrupt row rather than leave it visible as
    the difference between `total` and the buckets.

    `posting_closed` is gated on `APPLIED_STATUSES` rather than on the posting alone: a withdrawn
    attempt against a dead requisition is not an application waiting on an employer, and counting
    it would overstate the one figure this page exists to answer.

    `follow_up_due` is gated the same way and on the same reasoning, and it counts each JOB once:
    the key is `queue.followup.<job_id>`, so a job with three attempts holds ONE date, and
    counting the rows would report three pieces of work where the owner has one call to make.
    """
    by_status = dict.fromkeys(APPLICATION_STATUSES, 0)
    for row in rows:
        if row.status in by_status:
            by_status[row.status] += 1
    # Read ONCE for the whole band, as `_counts` reads it: the date cannot be allowed to move
    # between two rows of one report.
    today = local_today().isoformat()
    return {
        "total": len(rows),
        "by_status": by_status,
        "posting_closed": sum(
            1
            for row in rows
            if row.status in APPLIED_STATUSES and row.posting_status == STATUS_CLOSED
        ),
        # `<=`, never `==`: a date that slipped past unread is the one the owner most needs
        # counted. ISO-8601 dates compare lexicographically exactly as they compare
        # chronologically, so this needs no parse per row.
        "follow_up_due": len(
            {
                row.job_id
                for row in rows
                if row.status in APPLIED_STATUSES
                and (on := follow_ups.get(row.job_id)) is not None
                and on <= today
            }
        ),
        "quiet": sum(1 for row in rows if _is_quiet(row, now)),
        # The response rate's two halves, sent separately so the page prints "3 of 40" and never a
        # bare percentage over a denominator the reader cannot see.
        "submitted": sum(1 for row in rows if row.status in APPLIED_STATUSES),
        "responded": sum(1 for row in rows if row.status in RESPONSE_STATUSES),
    }


def application_events_payload(conn: Connection, application_id: int) -> dict[str, Any] | None:
    """`GET /api/applications/<id>/events`: one application's ledger, oldest first, or None when
    there is no such application."""
    if get_application(conn, application_id) is None:
        return None
    return {
        "events": [
            {
                "id": int(event.id),
                "event_type": str(event.event_type),
                "from_status": event.from_status,
                "to_status": event.to_status,
                "occurred_at": _iso_utc(event.occurred_at),
                "source": str(event.source),
                "note": event.note,
                # T385. What was sent, on the event that moved the application into applied.
                # None on every other event, on an imported application, and on any mark made
                # before T385: absent, never an empty object.
                "sent": (event.detail_json or {}).get("sent"),
                # Group D (18). The interview stage a move into `interviewing` named (T397); None
                # on every other event and on a move that named none.
                "stage": (event.detail_json or {}).get("stage"),
            }
            for event in get_application_events(conn, application_id)
        ]
    }


class SentCopy(StrEnum):
    """Whether the `_applied/` copy still holds the bytes recorded as sent (T386)."""

    MATCH = "match"
    ALTERED = "altered"
    #: Gone, unreadable, or the recorded path holds another job's folder or escapes `_applied/`.
    MISSING = "missing"
    #: The record names no `_applied/` folder: the lead had none, or its path was taken (T172).
    NOT_FILED = "not_filed"
    #: The record holds no hash: the PDF could not be read at mark time.
    UNVERIFIABLE = "unverifiable"


class SentCurrent(StrEnum):
    """Whether the PDF `/api/pdf/<posting>` serves now hashes equal to the one sent (T386)."""

    SAME = "same"
    DIFFERS = "differs"
    MISSING = "missing"
    UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True)
class SentCopyFile:
    """The `_applied/` copy, read once: `data` is the exact bytes that were hashed."""

    data: bytes
    filename: str


def sent_check_payload(
    conn: Connection, ctx: ApiContext, application_id: int
) -> dict[str, Any] | None:
    """`GET /api/applications/<id>/sent`: what was sent and whether the files still hold it (T386).

    None when there is no such application. An application with no `sent` (an import, a mark
    before T385, a failed snapshot) answers every key null: absent, never "nothing was sent".

    `copy` compares the recorded hash with the `_applied/` copy, `current` with the file the
    existing PDF route serves now, and `jd_changed` the recorded posting version with the current
    one. The page says which differs; the JD's own diff stays in `JdChanges` (T309).

    `posting_id` is the posting the record was taken for, read off its own `posting_version_id`
    (the marked posting's version, D-734), so the page's "current PDF" link opens the file this
    check compared and not a sibling the applied row resolved by another rule.
    """
    application = get_application(conn, application_id)
    if application is None:
        return None
    sent = latest_sent(get_application_events(conn, application_id))
    if sent is None:
        return {
            "sent": None, "posting_id": None, "copy": None, "current": None, "jd_changed": None
        }
    copy, _file = _sent_copy(ctx, sent, int(application.job_id))
    posting_id = _sent_posting(conn, sent)
    return {
        "sent": sent,
        "posting_id": posting_id,
        "copy": str(copy),
        "current": str(_sent_current(conn, ctx, sent, posting_id)),
        "jd_changed": _jd_changed(conn, sent, posting_id),
    }


def sent_copy_file(
    conn: Connection, ctx: ApiContext, application_id: int
) -> SentCopyFile | SentCopy | None:
    """`GET /api/applications/<id>/sent/pdf`: the `_applied/` copy, ONLY when its bytes hash equal
    to the recorded `pdf_sha256`; otherwise the `SentCopy` that says why. None when there is no
    such application or it holds no `sent`.

    Never a fallback to the canonical file: after a re-tailor that file is a résumé that was never
    sent, and serving it under "the sent PDF" is the exact error this route exists to prevent.
    """
    application = get_application(conn, application_id)
    if application is None:
        return None
    sent = latest_sent(get_application_events(conn, application_id))
    if sent is None:
        return None
    copy, file = _sent_copy(ctx, sent, int(application.job_id))
    return file if copy is SentCopy.MATCH and file is not None else copy


def _sent_copy(
    ctx: ApiContext, sent: dict[str, Any], job_id: int
) -> tuple[SentCopy, SentCopyFile | None]:
    """The copy's state, and its bytes when they match.

    The folder is the one the record names, and it must resolve inside `<queue>/_applied/` and
    identify itself (its `details.json`) as this job's: a path T172 later gave to another job is
    not this application's copy. The PDF is the `pdf_filename` that `details.json` names, a plain
    name that must resolve inside the folder. The bytes are read ONCE and hashed, so a match is
    a statement about exactly the bytes the route sends, not a file re-read after the check.
    """
    expected = sent.get("pdf_sha256")
    if not isinstance(expected, str):
        return SentCopy.UNVERIFIABLE, None
    recorded = sent.get("queue_folder")
    if not isinstance(recorded, str):
        return SentCopy.NOT_FILED, None
    applied_root = ctx.queue_root / APPLIED_DIR
    folder = (ctx.queue_root / recorded).resolve()
    if not _contained(folder, applied_root) or folder == applied_root.resolve():
        return SentCopy.MISSING, None
    details = _read_details(folder)
    if details is None or _as_int(details.get("job_id")) != job_id:
        return SentCopy.MISSING, None
    name = details.get("pdf_filename")
    if not isinstance(name, str) or not name or Path(name).name != name:
        return SentCopy.MISSING, None
    candidate = (folder / name).resolve()
    if not _contained(candidate, folder):
        return SentCopy.MISSING, None
    try:
        data = candidate.read_bytes()
    except OSError:
        return SentCopy.MISSING, None
    if hashlib.sha256(data).hexdigest() != expected:
        return SentCopy.ALTERED, None
    return SentCopy.MATCH, SentCopyFile(data=data, filename=name)


def _sent_posting(conn: Connection, sent: dict[str, Any]) -> int | None:
    """The posting whose version the record names, or None when it names none."""
    version = sent.get("posting_version_id")
    if not isinstance(version, int):
        return None
    posting_id = conn.execute(
        select(posting_versions.c.posting_id).where(posting_versions.c.id == version)
    ).scalar_one_or_none()
    return None if posting_id is None else int(posting_id)


def _sent_current(
    conn: Connection, ctx: ApiContext, sent: dict[str, Any], posting_id: int | None
) -> SentCurrent:
    """The file `/api/pdf/<posting_id>` serves now, hashed, against the recorded hash."""
    expected = sent.get("pdf_sha256")
    if not isinstance(expected, str):
        return SentCurrent.UNVERIFIABLE
    if posting_id is None:
        return SentCurrent.MISSING
    pdf = resolve_pdf(conn, ctx, posting_id)
    if not isinstance(pdf, PdfFile):
        return SentCurrent.MISSING
    try:
        actual = _file_sha256(pdf.path)
    except OSError:
        return SentCurrent.MISSING
    return SentCurrent.SAME if actual == expected else SentCurrent.DIFFERS


def _jd_changed(conn: Connection, sent: dict[str, Any], posting_id: int | None) -> bool | None:
    """Whether the posting's current version is a later one than the record names; None when
    either side is unknown."""
    recorded = sent.get("posting_version_id")
    if not isinstance(recorded, int) or posting_id is None:
        return None
    current = current_posting_versions(conn, [posting_id]).get(posting_id)
    return None if current is None else current.posting_version_id != recorded


# ---------------------------------------------------------------------------------------- the PDF


def resolve_pdf(conn: Connection, ctx: ApiContext, posting_id: int) -> PdfFile | PdfIssue:
    """The canonical PDF for one lead, or a typed refusal.

    **Containment is asserted, not assumed.** `artifacts.meta_json.pdf_uri` is a path this process
    wrote, but it is still a path out of the database being handed to `open()` on behalf of an
    HTTP request, so it is resolved and then required to sit under the applications root. Nothing
    outside that root is opened, whatever the row says — and `resolve()` is what makes the check
    hold, because a `..` segment survives a prefix comparison unless the path is normalised first.

    The download filename is the human-readable queue name, planned from the same pure function
    the queue folders are planned from, so what the browser saves matches what is on disk.
    """
    detail = queue_detail(conn, posting_id)
    if detail is None:
        return PdfIssue.NO_LEAD
    return _pdf_for(detail.row, ctx)


def _pdf_for(row: QueueRow, ctx: ApiContext) -> PdfFile | PdfIssue:
    """`resolve_pdf` past the lead lookup, so `sent_snapshot` hashes the file this route serves."""
    if row.pdf_uri is None:
        return PdfIssue.NO_PDF
    candidate = Path(row.pdf_uri).resolve()
    if not _contained(candidate, ctx.out_root):
        return PdfIssue.OUTSIDE_ROOT
    if not candidate.is_file():
        return PdfIssue.MISSING_FILE
    return PdfFile(path=candidate, filename=_pdf_filename(row, ctx))


def sent_snapshot(conn: Connection, ctx: ApiContext, posting_id: int) -> dict[str, Any] | None:
    """What a mark-applied records as sent (T385, D-734), or None when nothing was delivered.

    **It never raises.** The owner saying they applied is the record that matters, and this read
    touches config, the store, the PDF and every queue folder: a malformed taxonomy, an
    unreadable drain or a symlink loop must cost the snapshot, not the mark. Any failure returns
    None, and the event then carries no `sent`, as an imported one does.

    Read on the caller's READ connection before its write transaction: a detail read and a hash
    of the PDF's bytes are too slow to hold the write lock for (F6). The keys are exactly
    `SENT_KEYS`, which `mark_job_applied` enforces.

    **One source for each fact.** The artifact and the PDF are the ones `resolve_pdf` serves
    (`queue_detail`'s newest delivery, through `_pdf_for`), so the recorded hash is of the file
    the owner downloaded. The score, why, coverage, verdicts and provider are the detail pane's
    own row (`_row_json` over `_live_facts`), so T398 reads what the page showed and not a second
    computation. A PDF that cannot be read records `pdf_sha256: None` and the `PdfIssue` that
    says why; the mark still goes ahead, because the owner's statement that they applied is worth
    more than the hash.

    `persona` and `bundle_identity` come from the artifact's own `meta_json` (written by
    `reports/tailor.py` since P4 item 7 and the projection lineage). An older row without them
    reads None: unknown, never a guess from today's config.

    `queue_folder` is where reconcile will file the lead's queue copy, `_applied/<its folder
    name>`, or None when the lead has no folder. Reconcile keeps the name unless that path is
    already taken, when it widens the name or refuses the move (T172); so an occupied path also
    records None rather than another job's folder.

    `posting_version_id` here is the version as read; the writer replaces it with the one current
    inside its write transaction (`sent_detail`).
    """
    try:
        return _sent_snapshot(conn, ctx, posting_id)
    except Exception:  # the mark goes ahead without a snapshot; see above
        return None


#: `lane_decision`'s three drains as the words the snapshot records. A lane outside this map is a
#: new drain nobody named here, and `_sent_snapshot` fails on it rather than guess.
_SENT_LANES = {"": "apply", REVIEW_DIR: "review", CLOSED_DIR: "closed"}


def _sent_snapshot(conn: Connection, ctx: ApiContext, posting_id: int) -> dict[str, Any] | None:
    detail = queue_detail(conn, posting_id)
    if detail is None:
        return None
    row = detail.row
    facts = _live_facts(conn, ctx.settings, [row])[row.posting_id]
    # No follow-up, twins, recent applications or freshness: none is a key here, and each costs
    # a read.
    shown = _row_json(row, facts, ctx, None, (), (), {})
    artifact = conn.execute(
        select(artifacts.c.content_hash, artifacts.c.meta_json).where(
            artifacts.c.id == detail.artifact_id
        )
    ).one()
    meta: dict[str, Any] = artifact.meta_json or {}
    identity = {
        "master_content_hash": meta.get("master_content_hash"),
        "projection_bundle_digest": meta.get(f"{META_PREFIX}bundle_digest"),
        "projection_digest": meta.get(f"{META_PREFIX}projection_digest"),
    }
    pdf = _pdf_for(row, ctx)
    sha: str | None = None
    missing: str | None = None
    if isinstance(pdf, PdfFile):
        try:
            sha = _file_sha256(pdf.path)
        except OSError:  # removed between the check and the read
            missing = str(PdfIssue.MISSING_FILE)
    else:
        missing = str(pdf)
    version = current_posting_versions(conn, [posting_id]).get(posting_id)
    folder = lead_folder(ctx, posting_id)
    destination = None if folder is None else ctx.queue_root / APPLIED_DIR / folder.name
    return {
        "artifact_id": detail.artifact_id,
        "artifact_content_hash": artifact.content_hash,
        "pdf_sha256": sha,
        "pdf_uri": row.pdf_uri,
        "pdf_missing_reason": missing,
        "persona": meta.get("persona_id"),
        "bundle_identity": (
            identity if any(value is not None for value in identity.values()) else None
        ),
        "posting_version_id": None if version is None else version.posting_version_id,
        "queue_folder": (
            None
            if folder is None or destination is None or destination.exists()
            else f"{APPLIED_DIR}/{folder.name}"
        ),
        "score": shown["score"],
        "why": shown["why"],
        "lane": _SENT_LANES[lane_decision(row).lane],
        "coverage_fraction": shown["coverage"],
        "judge_verdict": row.judge_verdict,
        "provider": row.provider,
        "first_seen": shown["first_seen"],
        "posted_at": _iso_utc(detail.posted_at),
        "verdict": row.verdict,
    }


def _pdf_filename(row: QueueRow, ctx: ApiContext) -> str:
    try:
        return plan_lead_names(
            root=ctx.queue_root,
            owner_name=ctx.owner_name,
            company=row.company,
            title=row.title,
            identity_hash=_identity_hash(row),
        ).pdf
    except NameBudgetError:
        # The budget is a filesystem limit on a path being WRITTEN; nothing is being written
        # here, so an unplannable name costs the pretty filename and not the download.
        return Path(str(row.pdf_uri)).name


def _pdf_path(pdf_uri: str | None, out_root: Path) -> Path | None:
    """The PDF's path when it exists inside the applications root, else None.

    This is what `pdf_available` reports, and it is deliberately the same three checks
    `resolve_pdf` makes: a row that advertises a PDF the endpoint would refuse is a button that
    only fails.
    """
    if pdf_uri is None:
        return None
    candidate = Path(pdf_uri).resolve()
    if not _contained(candidate, out_root) or not candidate.is_file():
        return None
    return candidate


def _contained(candidate: Path, root: Path) -> bool:
    """`candidate` is `root` itself or sits under it. Both sides resolved before comparing.

    `is_relative_to` on resolved paths, not a string prefix: `/out-evil` starts with `/out` as a
    string and is not inside it.
    """
    try:
        return candidate.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


# ---------------------------------------------------------------------------------- reveal folder


def reveal_argv(platform: str, folder: Path) -> list[str] | None:
    """The platform's "show this folder" argv, or None where there is no handler.

    Shape and injection point taken from `notify/desktop.py`: a closed set of platforms, None for
    everything else, and the answer to "is this supported" derived from this one function so the
    capability flag and the behaviour cannot disagree.
    """
    if platform == "darwin":
        return ["open", str(folder)]
    if platform.startswith("linux"):
        return ["xdg-open", str(folder)]
    if platform == "win32":
        return ["explorer", str(folder)]
    return None


def reveal_supported(platform: str) -> bool:
    return reveal_argv(platform, Path(".")) is not None


def lead_folder(ctx: ApiContext, posting_id: int) -> Path | None:
    """This lead's queue folder, identified by the `posting_id` inside its `details.json`.

    Never by folder name (design §4.1). The owner may have renamed one, and slugging is lossy in
    the first place, so a name-derived lookup would be wrong in a way nothing would report.
    """
    entries, _unclassified = _index(ctx.queue_root.resolve())
    entry = entries.get(posting_id)
    return None if entry is None else entry.path


def reveal(ctx: ApiContext, posting_id: int, runner: Runner | None = None) -> dict[str, Any]:
    """Open the platform's file manager on one lead's queue folder.

    Refused rather than attempted when the resolved folder is not contained under the queue root.
    `_index` only ever yields children of that root, so this cannot currently fail — which is
    exactly why it is asserted: the check has to be here for the day the survey changes, not
    added afterwards.
    """
    if not reveal_supported(ctx.platform):
        return {"ok": False, "reason": f"no file-manager handler on {ctx.platform}"}
    folder = lead_folder(ctx, posting_id)
    if folder is None:
        return {"ok": False, "reason": "this lead has no folder in the queue yet"}
    if not _contained(folder, ctx.queue_root):
        return {"ok": False, "reason": "the folder resolved outside the queue root"}
    argv = reveal_argv(ctx.platform, folder)
    if argv is None:  # pragma: no cover - reveal_supported already answered this
        return {"ok": False, "reason": f"no file-manager handler on {ctx.platform}"}
    try:
        code = (runner or _default_runner)(argv)
    except OSError as exc:
        return {"ok": False, "reason": f"{argv[0]} could not be run: {exc.strerror}"}
    if ctx.platform == "win32":
        # `explorer.exe` exits 1 even when it opened the window. Checking its code would report
        # a failure toast on every successful reveal on Windows, which is worse than reporting
        # nothing: the owner would learn to ignore the toast.
        return {"ok": True}
    return {"ok": True} if code == 0 else {"ok": False, "reason": f"{argv[0]} exit {code}"}


def _default_runner(argv: list[str]) -> int:
    return subprocess.run(argv, check=False, capture_output=True).returncode


# --------------------------------------------------------------------------------------- the runs


def runs_payload(conn: Connection) -> dict[str, Any]:
    """`GET /api/runs`: the recent runs, with how many leads each delivered.

    `leads` is counted from `artifacts`, which is where a delivery is recorded — `runs` carries no
    such column. This retained artifact count includes maintenance renders; `kind` identifies
    delivery pipelines, scans and maintenance. Missing historical purpose is `unknown`.
    """
    delivered: dict[int, int] = {
        int(row[0]): int(row[1])
        for row in conn.execute(
            select(artifacts.c.run_id, func.count())
            .where(artifacts.c.kind == TAILORED_KIND, artifacts.c.run_id.is_not(None))
            .group_by(artifacts.c.run_id)
        ).all()
    }
    rows = conn.execute(
        select(runs, run_kind().label("kind")).order_by(runs.c.id.desc()).limit(RUNS_LIMIT)
    ).all()
    return {
        "runs": [
            {
                "id": int(row.id),
                "kind": row.kind,
                "incremental": bool(row.incremental),
                "started": _iso_utc(row.started_at),
                "finished": _iso_utc(row.finished_at),
                "status": row.status,
                "boards_attempted": row.boards_attempted,
                "boards_complete": row.boards_complete,
                "boards_partial": row.boards_partial,
                "boards_unchanged": row.boards_unchanged,
                "boards_head": row.boards_head,
                "boards_failed": row.boards_failed,
                "postings_seen": row.postings_seen,
                "new_count": row.new_count,
                "leads": delivered.get(int(row.id), 0),
            }
            for row in rows
        ]
    }


NEAR_MISS_PREFIX = "near-miss-"


def near_miss_payload(ctx: ApiContext) -> dict[str, Any]:
    """`GET /api/near-misses` (T303): the newest run's stored near-miss report.

    Computed at the end of each nightly run (`compute_near_miss_report`, written beside the
    funnel as `near-miss-<run_id>.json`), never on a page load: over every open posting's current
    evaluation it takes about two minutes on the live store (owner ruling 2026-11-17). Before the
    first such run there is nothing to show, said as `available: false`, never as zero.
    """
    run_id, report = _newest_report(ctx, NEAR_MISS_PREFIX)
    return {"available": False} if report is None else {
        "available": True, "run_id": run_id, **report
    }


def _newest_report(ctx: ApiContext, prefix: str) -> tuple[int | None, dict[str, Any] | None]:
    """The newest readable `<prefix><run_id>.json` a run stored, with its run; `(None, None)` when
    there is none."""
    listed = [
        *ctx.out_root.glob(f"{prefix}*.json"),
        *ctx.out_root.glob(f"*/{prefix}*.json"),
    ]

    def run_of(path: Path) -> int:
        stem = path.stem.removeprefix(prefix)
        return int(stem) if stem.isdecimal() else -1

    for path in sorted(listed, key=run_of, reverse=True):
        if run_of(path) < 0:
            continue
        report = _read_funnel_file(ctx, path)
        if report is not None:
            return run_of(path), report
    return None, None


def compute_near_miss_report(conn: Connection, settings: Settings) -> dict[str, Any]:
    """T303: open postings blocked by exactly one unmet requirement, for the run to store.

    The cohort is the postings that would be real leads but for that requirement, decided by the
    pipeline's own gates and never a filter of this module's: `hard_filter_verdict` (an excluded
    title, a foreign ad, a location outside the profile's target countries) and the role gate,
    where only `out_of_field` vetoes (a title it cannot place passes, as it does for the ranker).
    The location clauses are asked ARMED whatever `location_filter_mode` says, because the lane
    holds a lead outside the target countries either way (`review_gate.classify`).
    """
    profile_row = get_profile(conn)
    catalog = load_rules(settings.config_dir)
    identity = current_identity(conn, settings, catalog=catalog)
    if profile_row is None or identity is None:
        return {
            "profile": False,
            "blocked": 0,
            "one_unmet": 0,
            "near_misses": 0,
            "with_abstain": 0,
            "gated_out": [],
            "rules": [],
        }
    profile = profile_view_from_row(
        profile_row, load_entry_tier(settings.config_dir, profile_row)
    )
    role_taxonomy = load_role_taxonomy(settings.config_dir)
    blocking = frozenset(
        family
        for family, severity in catalog.materialised_policy(
            parse_policy(profile_row.eligibility_policy_json)
        ).items()
        if severity == "blocker"
    )

    def gate(title: str, locations: Sequence[str], remote_policy: str) -> str | None:
        veto = hard_filter_verdict(title, locations, remote_policy, profile, "hard")
        if veto is not None:
            return veto.clause
        role, _ = taxonomy_role_verdict(title, role_taxonomy)
        return "out_of_field" if role == "out_of_field" else None

    return {
        "profile": True,
        **near_misses(
            conn,
            profile_hash=identity[0],
            rules_hash=identity[1],
            engine_kind=ENGINE_KIND,
            engine_version=engine_version(),
            blocking=blocking,
            gate=gate,
        ),
    }


def funnel_payload(ctx: ApiContext, run_id: int) -> dict[str, Any] | None:
    """`GET /api/runs/<id>`: that run's own funnel artifact, passed through unchanged.

    `funnel-<id>.json` is the artifact designed for exactly this question and is already what
    `verify` reads, so nothing new is written and the page cannot disagree with the reconciliation.
    Located by glob rather than by reconstructing the day folder from the run's start date, the way
    `cli/verify_cmd.py` locates it: the run row may be gone while the artifact is not.
    """
    path = next(
        iter(
            sorted(ctx.out_root.glob(f"funnel-{run_id}.json"))
            or sorted(ctx.out_root.glob(f"*/funnel-{run_id}.json"))
        ),
        None,
    )
    return None if path is None else _read_funnel_file(ctx, path)


def _read_funnel_file(ctx: ApiContext, path: Path) -> dict[str, Any] | None:
    if not _contained(path, ctx.out_root):
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _count_or_none(value: object) -> int | None:
    """A funnel count, or `None` when the artifact did not measure it. Never a stand-in zero."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _funnel_trend_facts(funnel: dict[str, Any] | None) -> dict[str, Any]:
    """The things a run's trend point reads out of its funnel artifact.

    `newly_eligible` is the shortlist stage's run-scoped `judged`: candidate (eligible or
    uncertain) verdicts this run itself produced, which excludes cache hits on earlier runs.
    `resumes_built` is the tailor stage's `advanced`. Each is `None` when the artifact is gone,
    predates the measurement or did not instrument the stage, so a trend draws a gap, not a 0.
    `store_size` (T317) is the funnel's `{db_bytes, wal_bytes}`, each `None` when unreadable, and
    `None` itself for a funnel written before it was recorded.
    """
    facts: dict[str, Any] = {
        "stage_seconds": None,
        "newly_eligible": None,
        "resumes_built": None,
        "store_size": None,
    }
    if funnel is None:
        return facts
    size = funnel.get("store_size")
    if isinstance(size, dict):
        facts["store_size"] = {
            "db_bytes": _count_or_none(size.get("db_bytes")),
            "wal_bytes": _count_or_none(size.get("wal_bytes")),
        }
    durations = funnel.get("stage_durations")
    if isinstance(durations, list):
        seconds_by_stage: dict[str, float] = {}
        for row in durations:
            if not isinstance(row, dict):
                continue
            name, seconds = row.get("name"), row.get("seconds")
            if isinstance(name, str) and isinstance(seconds, int | float) and not isinstance(
                seconds, bool
            ):
                seconds_by_stage[name] = float(seconds)
        facts["stage_seconds"] = seconds_by_stage
    stages = funnel.get("stages")
    for stage in stages if isinstance(stages, list) else []:
        if not isinstance(stage, dict):
            continue
        if stage.get("name") == "shortlist":
            attribution = stage.get("run_scoped_attribution")
            if isinstance(attribution, dict):
                facts["newly_eligible"] = _count_or_none(attribution.get("judged"))
        elif stage.get("name") == "tailor":
            facts["resumes_built"] = _count_or_none(stage.get("advanced"))
    return facts


def run_trends_payload(conn: Connection, ctx: ApiContext) -> dict[str, Any]:
    """`GET /api/runs/trends`: the last `TRENDS_LIMIT` nightly runs, oldest first, one point each.

    Nightly means what every cross-run query means: a FINISHED, non-incremental `delivery` run
    (`run_kind`, D-680). The CLI's own rows (`top`, `doctor`, re-renders) are `maintenance` and
    never appear. Reads only the run rows, one directory listing and at most `TRENDS_LIMIT` small
    funnel files; no table scan, so it is cheap to call on every page load.

    Per run, `new_count` and `seconds` come from the run row; the stage times and the two counts
    come from its funnel artifact and are `None` when that is gone or older than the measurement.
    """
    rows = conn.execute(
        select(runs.c.id, runs.c.started_at, runs.c.finished_at, runs.c.new_count)
        .where(
            runs.c.finished_at.is_not(None), runs.c.incremental.is_(False), run_kind() == "delivery"
        )
        .order_by(runs.c.id.desc())
        .limit(TRENDS_LIMIT)
    ).all()
    wanted = {int(row.id) for row in rows}
    paths: dict[int, Path] = {}
    listed = [*ctx.out_root.glob("funnel-*.json"), *ctx.out_root.glob("*/funnel-*.json")]
    for path in sorted(listed):
        digits = path.stem.removeprefix("funnel-")
        if digits.isdecimal() and int(digits) in wanted:
            paths[int(digits)] = path
    points: list[dict[str, Any]] = []
    stage_names: list[str] = []
    for row in rows:  # newest first, so the newest run's stage order leads the union
        found = paths.get(int(row.id))
        facts = _funnel_trend_facts(None if found is None else _read_funnel_file(ctx, found))
        for name in facts["stage_seconds"] or {}:
            if name not in stage_names:
                stage_names.append(name)
        points.append(
            {
                "id": int(row.id),
                "started": _iso_utc(row.started_at),
                "finished": _iso_utc(row.finished_at),
                "seconds": (
                    None
                    if row.started_at is None
                    else (row.finished_at - row.started_at).total_seconds()
                ),
                "new_count": row.new_count,
                **facts,
            }
        )
    points.reverse()
    return {"stage_names": stage_names, "runs": points}


def build_economics_payload(conn: Connection, ctx: ApiContext) -> dict[str, Any]:
    """`GET /api/build-economics` (T310): what the résumé builds cost and whether they were used.

    The run rows are `run_trends_payload`'s (nightly delivery runs only, so the CLI's own rows
    never appear), newest first, each with the résumés the run built from `artifacts`. No run
    records a per-lead tailor time, so `tailor_seconds` is the whole `tailor` stage and
    `seconds_per_resume` is that divided by the run's builds: an AVERAGE, and an upper bound,
    because the stage also delivers review-lane stubs and runs the gate backlog. Both are `None`
    when the funnel artifact is gone or did not time the stage, never zero.
    """
    trend = run_trends_payload(conn, ctx)["runs"]
    counts = built_per_run(conn, [point["id"] for point in trend])
    rows: list[dict[str, Any]] = []
    for point in reversed(trend):
        built = counts[point["id"]]["built"]
        seconds = (point["stage_seconds"] or {}).get("tailor")
        rows.append(
            {
                "id": point["id"],
                "finished": point["finished"],
                "built": built,
                "not_rendered": counts[point["id"]]["not_rendered"],
                "tailor_seconds": seconds,
                "seconds_per_resume": seconds / built if seconds is not None and built else None,
            }
        )
    return {"runs": rows, **lead_outcomes(conn)}


__all__ = [
    "FALLBACK_OWNER_NAME",
    "NOTE_MAX_CHARS",
    "QUIET_AFTER_DAYS",
    "RESPONSE_STATUSES",
    "RUNS_LIMIT",
    "SETTABLE_STATUSES",
    "TAXONOMY_KIND",
    "GAPS_MAX_DAYS",
    "TERM_CACHE_MAX",
    "TRENDS_LIMIT",
    "ApiContext",
    "CacheIdentity",
    "LiveFacts",
    "PdfFile",
    "PdfIssue",
    "Runner",
    "SentCopy",
    "SentCopyFile",
    "SentCurrent",
    "answers_payload",
    "application_events_payload",
    "build_economics_payload",
    "detail_payload",
    "form_questions_payload",
    "funnel_payload",
    "lead_folder",
    "queue_and_limits",
    "queue_payload",
    "rejected_payload",
    "resolve_owner_name",
    "resolve_pdf",
    "reveal",
    "reveal_argv",
    "reveal_supported",
    "run_trends_payload",
    "runs_payload",
    "sent_check_payload",
    "sent_copy_file",
]
