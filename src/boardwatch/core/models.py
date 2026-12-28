"""Boundary models (§3.3, D22). Pydantic v2 frozen models — §6.1 'Pydantic at boundaries'.

ResponseValidators carries response *metadata only*, never bodies (D15).
BoardRequest.url is the exact, canonical http_cache key: query params included,
stable ordering — byte-equality is the cache contract.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, Literal, NamedTuple, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

# `head` (T340, D-721): a newest-first listing read only to its head. It lists real postings and
# closes nothing, like `partial`, but it did what it set out to do, so it is its own status.
SnapshotStatus = Literal["complete", "partial", "failed", "unchanged", "head"]
RemotePolicy = Literal["remote", "hybrid", "onsite", "unknown"]


class ResponseValidators(BaseModel):
    model_config = ConfigDict(frozen=True)

    etag: str | None = None
    last_modified: str | None = None


#: (title, locations, remote policy) -> why a listing needs no detail fetch, or None to fetch it.
ListingGate = Callable[[str, Sequence[str], str], str | None]


class GatedListing(NamedTuple):
    """A listed posting whose detail was not fetched: enough to audit the decision by reading it."""

    provider_posting_id: str
    title: str
    reason: str


#: Why a posting has no detail yet (T354). Closed catalog: an out-of-catalog kind can never
#: become a new bucket in `pending_details`.
PendingKind = Literal["failed", "deferred"]


class PendingDetail(NamedTuple):
    """T354: one listing row whose detail read has not landed, kept OUT of `postings` so
    ranking, eligibility and delivery never see a posting with no evidence.

    `listing` is the listing row as served (what `parse_posting` needs beside the detail).
    `first_seen_at`/`last_seen_at` are LISTING sightings, never detail-read times: a healed
    detail inserts with these, because a detail read is not a sighting (`scan.apply`).
    """

    provider_posting_id: str
    listing: dict[str, Any]
    kind: PendingKind
    first_seen_at: datetime
    last_seen_at: datetime
    failed_nights: int
    last_tried_at: datetime | None = None
    last_status: int | None = None


#: What one scan did with a pending record (T354). `failed`/`deferred` keep or create the
#: record (upserted with the sighting and counters carried here); `healed` drops it because
#: the posting now exists; `gone`/`expired`/`dropped` drop it with no live posting: the
#: detail answered gone, the 14-day bound ran out, or a full sweep no longer lists the id.
PendingDisposition = Literal["failed", "deferred", "healed", "gone", "expired", "dropped"]


class PendingDetailOutcome(NamedTuple):
    """One pending record's account of this scan, written back by `scan.apply` in the
    board's own transaction. Provider-neutral: the store never learns what a detail URL is."""

    provider_posting_id: str
    listing: dict[str, Any]
    kind: PendingKind
    first_seen_at: datetime
    last_seen_at: datetime
    failed_nights: int
    last_tried_at: datetime | None
    last_status: int | None
    disposition: PendingDisposition


class BoardRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str
    slug: str
    url: str  # canonical fetch URL == the http_cache key (D22)
    validators: ResponseValidators | None = None
    # provider_posting_ids already stored for this company. Multi-endpoint providers
    # (SmartRecruiters) use this to skip detail fetches for postings already seen.
    # NOT part of the cache key — it never affects `url`.
    known_posting_ids: frozenset[str] = frozenset()
    # Max secondary (per-posting) requests a multi-endpoint provider may make for this
    # board in this scan. Single-request providers ignore it. Also not part of the key.
    detail_budget: int = 50
    # What the listing alone already rules out, when the operator armed it. A callable and not a
    # verdict list because a posting's listing is only known once the provider has paged it.
    listing_gate: ListingGate | None = Field(default=None, repr=False)
    # T348: list only the postings released after this instant (`scan/sweep.py`). None lists the
    # whole board. Not part of the cache key either: a filtered response is never validated.
    released_after: datetime | None = None
    # T340: list only the board's head, stopping at T338's rule (`scan/sweep.head_scan`).
    head_scan: bool = False
    # T354: this board's pending-detail records (`store.pending_details`), handed over at
    # dispatch so the provider retries them by direct detail read after the board's own new
    # rows, without rediscovering them in the listing. Empty for a provider with no retry.
    pending_details: tuple[PendingDetail, ...] = ()


# The structured fields an observation can declare it is NOT the record of truth for (D-414(a)).
#
# MECHANISM CHOSEN: the observation declares them, and `scan.apply._refreshed_fields` drops
# exactly those columns from the UPDATE. The alternative considered and REJECTED was a precedence
# rule keyed on observation ORIGIN — rank a lane below a provider scan and refuse the lower-ranked
# write. Three reasons, the first decisive:
#
#   1. Fidelity varies WITHIN one lane's single `collect()`. The Indeed lane files a hit under a
#      real provider's `(company_id, provider_posting_id)` when the employer's apply URL
#      dereferences (tier 1) and under its own key when it does not (tier 2). For a tier-2 row
#      that lane is the only observer there will ever be and must keep refreshing every field;
#      for a tier-1 row it is reading someone else's posting through an aggregator's index. A
#      rank attached to the lane cannot tell those apart, so it would either freeze tier-2 rows
#      nothing else will ever refresh or keep clobbering tier-1 rows. hiring.cafe makes the same
#      point from the other side: it re-fetches the employer's own board and hands on the
#      PROVIDER's `RawPosting` verbatim, so ranking it below a board scan would demote data that
#      is not secondhand at all.
#   2. Precedence has to know what wrote the row LAST, and no column carries that. It needs a
#      migration plus a backfill, and every pre-existing row starts at an unknown origin — which
#      must fail open to avoid freezing the corpus, reproducing the defect for exactly the rows
#      that already have it.
#   3. It puts the knowledge in the writer rather than at the construction site. `apply_board`
#      would have to classify by lane name, and a name is a string nobody can typecheck — the
#      thing this repo refuses everywhere else.
#
# Named for `RawPosting`'s OWN fields, never for the columns they land in: an observation knows
# what it saw, not what `scan.apply` writes. `title` therefore carries `normalized_title` with it
# and `salary` carries all four salary columns, so a declaration can never half-refuse a derived
# column and leave a row internally inconsistent.
#
# `body_text` IS THE ONE THAT MATTERS MOST, and it is declarable for a reason the structured
# fields do not share. The others move a score or a filter; the body moves a VERDICT. Eligibility
# reads the CURRENT `posting_versions` row, and `scan.apply` makes an observation with a different
# content hash the current version, so an aggregator body silently becomes the document every
# eligibility rule quotes. Measured against the shipped `rules.yaml`: an employer body of
# `Visa sponsorship is available.` evaluates `eligible` on `work_auth:sponsorship_available`, and
# a 31-character aggregator rendering of the SAME posting reading `Applicants must be US citizens.`
# evaluates `ineligible` on `work_auth:us_citizen_required`, quoting the span `must be US citizens`.
# The keystone invariant demands that an `INELIGIBLE` carry a quoted span from the frozen JD; that
# verdict HAS one, and the span is real, but it was cut from the wrong document — so the invariant
# passes syntactically while failing in substance, which is worse than no span at all. Declaring
# `body_text` secondhand is what keeps the evidence chain pointing at the employer's own text.
SecondhandColumnField = Literal[
    "title",
    "url",
    "locations",
    "remote_policy",
    "department",
    "posted_at",
    "updated_at",
    "body_text",
    "salary",
    "raw_json",
]

# `"liveness"` is the one declarable member that is not a column family: it says the observation
# is NOT EVIDENCE THE POSTING IS ALIVE. `scan.apply._apply_listed` treats every listing as a
# sighting — it resets `consecutive_missing` (D23) and `death_strikes` (D-325), bumps
# `last_seen_at` and reopens a `closed` row — and that premise holds for anything that fetched
# something. `lanes/jobapps.py` fetches nothing: it walks a static local directory
# (`_source_url` returns `file://...`) and re-lists every record in it on every run, so the miss
# a board scan measured an hour earlier is erased by a file read. Measured on the live store
# before this member existed: Twilio #110283 and Cohere #188104 sit on WATCHED boards whose
# `complete` scans no longer list them (checked against `boards-api.greenhouse.io` and
# `api.ashbyhq.com` directly), and both read `consecutive_missing = 0, status = open`; of the
# 2,481 rows that lane created, 2,478 are open and 3 have ever closed, and 90 of the open ones
# are on watched boards whose own evidence was erased every run.
#
# It is orthogonal to the column members and declared ALONGSIDE them, never instead: fidelity is
# "whose reading of this field is better" and liveness is "did anyone look at all". A jobapps
# tier-1 record declares both, tiers 2 and 3 declare this one alone — a lane-keyed row is still
# the only observer its columns will ever have, and it can still close through the death probe.
#
# NOT every secondhand observation: hiring.cafe re-fetches the employer's own board and the
# LinkedIn / Indeed / jsonld lanes are served by a live index, so their listings are real
# sightings of a posting that is being served right now. That is why this member is OUTSIDE
# `CONVERGED_SECONDHAND` below and must be declared explicitly.
SecondhandField = Literal[SecondhandColumnField, "liveness"]

# The declaration a lane makes when its hit CONVERGES onto a real provider's
# `(company_id, provider_posting_id)`: every COLUMN it carries is its own rendering of a posting
# the board scan is the record of truth for, so it declares the lot and refreshes liveness alone.
# Derived from `SecondhandColumnField` rather than spelled out: a column added later must default
# to "the converging lane does not own this", and a hand-written list would silently default it
# the other way -- the direction that deletes a lead. Deriving from the COLUMN alias is what keeps
# `"liveness"` out: a converged hit off a live index IS a sighting, and a lane that did not fetch
# adds the member itself.
#
# It is NOT a property of a lane, it is a property of ONE HIT. Fidelity varies within a single
# `collect()` (see reason 1 above), so a lane declares this on its converged tier and nothing on
# the tiers where it files under its own key and is the only observer that row will ever have.
CONVERGED_SECONDHAND: frozenset[SecondhandField] = frozenset(get_args(SecondhandColumnField))


class RawPosting(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider_posting_id: str
    title: str
    url: str
    locations: list[str]
    department: str | None = None
    remote_policy: RemotePolicy = "unknown"
    posted_at: datetime | None = None
    updated_at: datetime | None = None
    body_text: str
    raw_json: dict[str, Any]
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    salary_period: str | None = None
    # Fields this observation is not the record of truth for (see `SecondhandField`). EMPTY by
    # default, and that default is what keeps every provider scan byte-identical: an undeclared
    # observation writes exactly the columns D25 has always had it write, so the six-provider
    # contract is preserved rather than reasoned about again.
    #
    # It is NOT a claim that every provider `None` is an observed absence — it is not one.
    # `workable.py` writes `updated_at=None` because Workable exposes no update timestamp at all,
    # and `workday.py` writes `department=None` and `updated_at=None` for the same reason on both
    # CXS endpoints. Those `None`s are gaps in the FEED, not readings of an empty field. They are
    # left undeclared anyway because declaring them would change six providers' behaviour to fix
    # nothing: a provider is still the only observer its own board will ever have, so freezing a
    # column it cannot report just pins whatever happened to land there first.
    secondhand: frozenset[SecondhandField] = frozenset()
    # T354: the LISTING sightings a healed pending detail carries, in place of the retry's
    # own time. `None` on an ordinary observation, whose sighting is the apply's `now`.
    # Private on purpose: these are apply bookkeeping, not provider evidence.
    _pending_first_seen_at: datetime | None = None
    _pending_last_seen_at: datetime | None = None


class BoardSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: SnapshotStatus
    postings: list[RawPosting]
    url: str  # echoed from the request (cache key)
    observed_validators: ResponseValidators | None = None
    error: str | None = None
    # Board-level dead response, classified by the provider from a typed fetch failure.
    # Detail failures, timeouts and parser errors are never evidence a board moved.
    dead: bool = False
    # The FULL live board inventory when a provider fetched only a subset of details
    # (SmartRecruiters skips known postings). _process_missing prefers this; single-
    # request providers leave it empty and it falls back to the applied postings.
    listed_ids: frozenset[str] = frozenset()
    # Coverage instrument (D-271). None means the board stated no total — NEVER backfill
    # with len(postings); an unfailable ratio is worse than no ratio.
    board_reported_total: int | None = None
    # DISTINCT posting ids the board listed this run — counted off the raw rows, BEFORE the
    # detail budget truncated anything and BEFORE any per-row parse failure dropped one, with
    # id-less rows excluded. All six providers mean exactly this (`providers/base.py`'s
    # count_listed_ids for the four single-request ones, `len(listed_ids)` for SmartRecruiters
    # and Workday); the column is persisted, so a provider meaning something else by it writes
    # a row that can never be corrected. `board_reported_total - board_enumerated` is therefore
    # a LISTING shortfall, never a parse-failure count.
    board_enumerated: int | None = None
    # Listed but not materialised because detail_fetch_budget was exceeded. Typed here so the
    # number stops living only as English inside board_scans.error.
    detail_deferred: int | None = None
    # Listed postings the request's `listing_gate` ruled out. They stay in `listed_ids`, so nothing
    # closes, and nothing records them as seen: the next scan asks again, with whatever the profile
    # and taxonomy say by then. That is this quarantine's drain (D-663).
    gated_listings: tuple[GatedListing, ...] = ()
    # True when the provider's stated total was a censor value and board_reported_total came
    # from a second, uncapped path. A TYPED flag: never re-derive this by parsing a message.
    board_total_censored: bool | None = None
    # Wall-clock seconds the FETCH took, measured at the one seam every board passes through
    # (`scan/workers.fetch_board_job`). `None` means NOT TIMED, never zero: a lane builds its
    # own snapshots and never goes through that seam, and a run that reports 0.0 for an
    # untimed board would understate the only cost that matters. `board_scans.started_at`
    # cannot answer this — `apply_board` is handed an already-fetched snapshot and stamps
    # `started_at` at the top of the APPLY, so those timestamps sum to seconds across a
    # ~57-minute run and time the DB write alone.
    fetch_seconds: float | None = None
    # T74. Requests this board retried, and requests it ABANDONED, because the service answered
    # a status its own provider classifies as a TRANSIENT THROTTLE rather than a refusal
    # (eightfold's HTTP 405). Two counters, not one, because they answer different questions:
    # `throttle_retries` is what the throttle COST the board in extra requests, and
    # `throttle_exhausted` is the number of requests whose rows this run simply does not have.
    # `None` means the provider does not instrument throttling at all, which is not the same
    # claim as zero — the distinction `board_reported_total` already draws for coverage.
    #
    # A non-zero `throttle_exhausted` is what forces `partial` in the provider. It is TYPED for
    # exactly that reason: a retry whose only trace is English inside `error` is a silent retry,
    # and a silent retry masks a provider going permanently 405 — the monitoring failure the
    # keystone invariant refuses (a thing that cannot fire must be visible, not invisible).
    throttle_retries: int | None = None
    throttle_exhausted: int | None = None
    # T560: this is `board_deadline_seconds`' verdict, not the provider's. Such a board is not
    # asked a second time, whatever counts it carries.
    capped: bool = False
    # T340's shadow, from a paged newest-first provider (Workday, SmartRecruiters, Oracle HCM):
    # listing pages this scan requested, how many a head scan would have read, and the rows this
    # scan detail-fetches that sat on the pages it would have skipped (`base.head_shadow`).
    # `None` means the provider does not compute it, never zero.
    listing_pages: int | None = None
    head_pages: int | None = None
    head_missed: int | None = None
    # How many newest-first date runs the listing was (`base.date_runs`, D-710). T340's recommended
    # option lists a board in full when its last full listing had 2+.
    listing_runs: int | None = None
    # T343: what this board's requests cost, from its `BoardClock` (`scan/workers.fetch_board_job`):
    # the requests it made, their seconds inside the send (no pacing, no wait for the host's lock),
    # and the details its provider's loop started. `None` when the board did not run through that
    # seam (a lane's row, or a board its cap failed whose thread never ended), never zero.
    fetch_requests: int | None = None
    request_seconds: float | None = None
    detail_fetches: int | None = None
    # T348: the request's `released_after`, carried by every snapshot of a window listing, its
    # failures and the cap's verdict on it included (`scan/workers.py`), so its row says it read
    # a slice. Such a snapshot states no `board_reported_total` or `board_enumerated`: both would
    # describe the slice, and every reader of them means the whole board.
    released_after: datetime | None = None
    # T340: the request's `head_scan`, carried the same way: a head listed the board's newest
    # pages, states no board totals, no run count and no shadow, and is never a full listing.
    head_scan: bool = False
    # T354: pending-detail records this scan opened, kept, dropped or healed, reconciled
    # into `pending_details` by `scan.apply` in this board's transaction. Typed, so the
    # outcome never has to be recovered by parsing `error`.
    pending_outcomes: tuple[PendingDetailOutcome, ...] = ()
    # T354e: retry GETs this scan actually issued against pending records, counted by
    # the provider where the retry request is decided. 0 when the provider has no retry
    # or made none — measured, never a guess at "some".
    pending_retry_gets: int = 0

    @model_validator(mode="after")
    def _postings_empty_for_unchanged_and_failed(self) -> BoardSnapshot:
        if self.status in ("unchanged", "failed") and self.postings:
            raise ValueError(f"postings must be empty for status={self.status!r} (D15)")
        return self
