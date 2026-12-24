"""Provider protocol (§3.3, amended by D22; BoardHealth amended by D27)."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import date, timedelta
from enum import StrEnum
from typing import Any, NamedTuple, Protocol, TypeVar, runtime_checkable
from urllib.parse import SplitResult, urlsplit

from boardwatch.core.clock import utcnow
from boardwatch.core.models import BoardRequest, BoardSnapshot, GatedListing, RawPosting
from boardwatch.core.politeness import Fetcher, FetchFailure


class BoardHealth(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    DEAD = "dead"
    ERROR = "error"
    UNREACHABLE = "unreachable"  # D27: no HTTP response received (transport-level, after retries)


def health_from_failure(exc: FetchFailure, *, dead_status: int = 404) -> BoardHealth:
    """D27 mapping for a FetchFailure: status_code is None (transport) → UNREACHABLE;
    the provider dead signature → DEAD; any other HTTP error → ERROR. Parse failure of
    a 200 body is the provider's own concern (it maps to ERROR there), not this helper."""
    if exc.status_code is None:
        return BoardHealth.UNREACHABLE
    if exc.status_code == dead_status:
        return BoardHealth.DEAD
    return BoardHealth.ERROR


def has_id(value: Any) -> bool:
    """Whether a listing row's id can key a posting. Null, absent and blank cannot: every such row
    on a board would share one key, so the row is refused and never becomes a posting."""
    return value is not None and bool(str(value).strip())


def count_or_none(raw: Any) -> int | None:
    """A stated JSON count as an int, or None for anything that is not a finite number: `bool` is
    an `int` in Python, and `json.loads` accepts NaN and Infinity, which `int()` raises on."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        return int(raw)
    except (ValueError, OverflowError):
        return None


def split_page_url(url: str) -> SplitResult | None:
    """`urlsplit(url)`, or None for a URL it cannot split or whose port is out of range.
    `urlsplit` raises on the first and `.port` raises on the second."""
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        return None
    return parts


def count_listed_ids(rows: Iterable[Any], id_key: str) -> int:
    """`BoardSnapshot.board_enumerated` for a single-request provider: the number of DISTINCT
    posting ids the board listed this run.

    Counted off the RAW rows — before the detail budget truncates anything and before a
    per-row parse failure drops one — because the column exists so that
    `board_reported_total - board_enumerated` is a *listing* shortfall. `len(postings)` would
    make it a parse-failure count instead, and every provider would mean something different
    by the same persisted column (D-271).

    A row with no usable id is excluded rather than counted, which is what makes the live
    Mastercard case visible: SmartRecruiters reported 1129 and could only key 1128, and an
    id-less row is precisely a posting we cannot fetch, dedupe, or close.
    """
    return len(
        {
            str(row[id_key])
            for row in rows
            if isinstance(row, dict) and has_id(row.get(id_key))
        }
    )


def board_clock_deferral(deferred: int) -> str:
    """The `errors` note for a detail phase stopped by `Fetcher.request_fits_board_deadline`
    (T243). The count itself travels as `BoardSnapshot.detail_deferred`; this is the run log's."""
    return (
        f"detail phase stopped before the board deadline: {deferred} unseen postings "
        "deferred to the next scan"
    )


GONE_STATUSES = frozenset({404, 410})
"""A detail read answering one of these says that job is gone, and nothing about the board."""

MAX_GONE_DETAILS = 3
"""A listing can lag its details by a few jobs; more than this with none read is a detail service
that moved, which answers gone for everything and must stay loud."""


def detail_phase_failed_board(*, attempted: int, unread: int, gone: int) -> bool:
    """Whether a scan's detail reads fail the whole board: none of `attempted` was read, and
    either one of the `unread` failed some other way than `gone` or too many are gone."""
    return attempted > 0 and unread == attempted and (unread > gone or gone > MAX_GONE_DETAILS)


_Listed = TypeVar("_Listed")

HEAD_QUIET_PAGES = 2
"""T340's stop rule, measured by T338 (2026-11-24): a newest-first head scan stops after this many
consecutive pages holding neither a new row nor a fresh one. At 1 it missed fresh Workday rows."""


RUN_RESTART_AGE_DAYS = 20
"""A listing's date run ends where a row dated within a day follows a row this many days old.
Measured 2026-11-25 (R-063): some Workday listings are two or more newest-first runs back to back,
each ending in "30+ Days Ago" before the next starts at "Posted Today"."""


class HeadShadow(NamedTuple):
    listing_pages: int
    head_pages: int
    head_missed: int
    listing_runs: int | None = None


def head_scan_shadow(pages: Sequence[Sequence[tuple[bool, bool]]]) -> HeadShadow:
    """Where a head scan would have stopped on this full listing, and what it would have missed.

    `pages` is the listing as it was requested, one entry per page in order, each row a pair
    `(new, fresh)`: `new` when the row is not an open posting and the listing gate kept it (a row
    this scan detail-fetches), `fresh` when its listed date is within the last day. A head scan
    stops after HEAD_QUIET_PAGES consecutive pages with neither; `head_missed` counts the new rows
    on the pages it would not have read. This is a SHADOW: nothing reads it to change a scan.
    """
    quiet = 0
    for index, page in enumerate(pages):
        quiet = 0 if any(new or fresh for new, fresh in page) else quiet + 1
        if quiet >= HEAD_QUIET_PAGES:
            missed = sum(new for later in pages[index + 1 :] for new, _ in later)
            return HeadShadow(len(pages), index + 1, missed)
    return HeadShadow(len(pages), len(pages), 0)


def date_runs(days: Sequence[date | None], today: date) -> int:
    """How many newest-first date runs a listing is, in listing order (D-710).

    A run restarts at a row dated within a day once the current run has reached a row at least
    RUN_RESTART_AGE_DAYS old. Unreadable dates are skipped: they neither end a run nor start one.
    A head scan reads only the first run's head, so T340's recommended option lists such a board
    in full.
    """
    if not days:
        return 0
    runs, oldest = 1, 0
    for day in days:
        if day is None:
            continue
        age = (today - day).days
        if age <= 1 and oldest >= RUN_RESTART_AGE_DAYS:
            runs, oldest = runs + 1, 0
        oldest = max(oldest, age)
    return runs


def listed_within_a_day(day: date | None, today: date) -> bool:
    """A row's freshness for the head scan. An unreadable date is fresh: the head scan then keeps
    paging, which costs requests and never a lead."""
    return day is None or day >= today - timedelta(days=1)


def head_shadow(
    listed: Sequence[_Listed],
    page_ends: Sequence[int],
    new_ids: frozenset[str] | set[str],
    row_id: Callable[[_Listed], str],
    row_day: Callable[[_Listed, date], date | None],
) -> HeadShadow:
    """`head_scan_shadow` over a provider's listing: `listed` in listing order, `page_ends[i]` the
    number of rows collected once page i was read (a page that added none still counts)."""
    today = utcnow().date()
    pages, start = [], 0
    for end in page_ends:
        pages.append(
            [
                (row_id(row) in new_ids, listed_within_a_day(row_day(row, today), today))
                for row in listed[start:end]
            ]
        )
        start = end
    runs = date_runs([row_day(row, today) for row in listed], today)
    return head_scan_shadow(pages)._replace(listing_runs=runs)


_Row = TypeVar("_Row")


def apply_listing_gate(
    request: BoardRequest,
    unseen: list[_Row],
    read: Callable[[_Row], tuple[str, str, Sequence[str], str]],
) -> tuple[list[_Row], tuple[GatedListing, ...]]:
    """Split unseen rows into those worth a detail fetch and those the listing already rules out.

    Called before the detail budget is sliced, so a gated row never spends it. `read` gives a row's
    (id, title, locations, remote policy) from the LISTING alone.
    """
    gate = request.listing_gate
    if gate is None:
        return unseen, ()
    kept: list[_Row] = []
    gated: list[GatedListing] = []
    for row in unseen:
        try:
            posting_id, title, locations, remote_policy = read(row)
            reason = gate(title, locations, remote_policy)
        except (AttributeError, KeyError, TypeError, ValueError):
            reason = None  # a listing the detail may still parse must not fail the whole board
        if reason is None:
            kept.append(row)
        else:
            gated.append(GatedListing(posting_id, title, reason))
    return kept, tuple(gated)


def detail_phase_stops(fetcher: Fetcher, *, kept: bool, left: int, errors: list[str]) -> bool:
    """Whether a provider's detail loop stops here, before its next unseen detail (T243, T248).

    The ONE stop every detail loop shares. True once `Fetcher.request_fits_board_deadline` is
    false, because past that point the board's clock could end the next request, and a board its
    clock cuts is failed and keeps nothing. Never before a posting is KEPT (`kept`): until then
    each detail goes out and the cap cuts it as before T243, so a stop never leaves a `partial`
    that kept nothing (an inactive, withdrawn or failed first detail is not remembered, so that
    `partial` would repeat every scan). On True the `left` unseen postings are noted in `errors`;
    the caller slices `unseen` to what it attempted and breaks, and its `detail_deferred` then
    counts the rest. On False the caller starts that detail, and it is counted on the board's clock
    (T343); a row the caller then skips without a request (Apple's row with no title slug) still
    counts.
    """
    if kept and not fetcher.request_fits_board_deadline():
        errors.append(board_clock_deferral(left))
        return True
    fetcher.count_detail()  # the caller starts this detail now (T343)
    return False



# Subdomain labels that name a CAREER SITE rather than an employer. CLOSED catalog: a host
# whose every label is in here derives NO employer name at all, rather than falling through to
# the next label along and returning a vendor's or a registrar's word for it.
_CAREER_SITE_LABELS = frozenset(
    {
        "apply", "career", "careers", "employment", "hire", "hiring", "job", "jobs", "join",
        "opportunities", "recruiting", "recruitment", "talent", "work", "www",
    }
)


def employer_label_from_host(host: str, *, vendor_suffixes: tuple[str, ...] = ()) -> str | None:
    """The employer's own token out of a board HOST, or None when the host does not name one.

    The rule is THE FIRST LABEL THAT IS NOT A CAREER-SITE WORD, after any of the provider's own
    vendor suffixes is removed and the host's public label is dropped. Deliberately not "the
    registrable domain": that needs the public suffix list, and without one `acme.co.uk` reads
    as `co`. Measured against every host shape
    in the registry, the first-label rule is right on all of them —
    `careers.qualcomm.com` -> `qualcomm`, `jobs.northropgrumman.com` -> `northropgrumman`,
    `acme.eightfold.ai` -> `acme`, `ngc.wd1.myworkdayjobs.com` -> `ngc`,
    `acme.fa.us2.oraclecloud.com` -> `acme` — and it is right on `acme.co.uk` too.

    NO CASE IS INVENTED. The token is returned exactly as the (already lowercased) host spells
    it, because any capitalization would be a guess: `northropgrumman` cannot be word-split
    without a dictionary, and a wrong display name is cosmetic while a wrong EMPLOYER name
    merges two companies' postings. `normalize_company` folds case anyway, so the casing has no
    effect on whether two rows for one employer group.

    None means "this host does not name an employer" — the caller must leave the existing name
    alone and REPORT it, never guess.
    """
    candidate = host.strip().lower().strip(".")
    vendor = next((s for s in vendor_suffixes if candidate.endswith(s)), None)
    if vendor is not None:
        # The suffix already carried the public part, so what remains is tenant labels only.
        labels = [label for label in candidate[: -len(vendor)].split(".") if label]
    else:
        labels = [label for label in candidate.split(".") if label]
        # Drop the public part. Only the LAST label, not a public-suffix lookup: one label is
        # what every registry host needs dropped, and dropping one too few leaves `acme.co.uk`
        # reading `acme` (right) while a PSL-less attempt at two would read `co.uk` as the whole
        # domain. What this buys is that `jobs.com` derives NOTHING instead of `com` — an
        # all-career-site host is reported, never guessed at.
        labels = labels[:-1] or labels
    for label in labels:
        if label not in _CAREER_SITE_LABELS:
            return label
    return None


class Provider(Protocol):
    name: str
    # public paste hostnames a user would enter; distinct from board_url()'s API host
    board_hosts: tuple[str, ...]

    def board_url(self, slug: str) -> str:
        """Canonical fetch URL == the http_cache key; stable parameter order."""
        ...

    def fetch_board(self, fetcher: Fetcher, request: BoardRequest) -> BoardSnapshot: ...

    def healthcheck(self, fetcher: Fetcher, slug: str) -> BoardHealth: ...


@runtime_checkable
class PostingRefetcher(Protocol):
    """The OPTIONAL half of the provider contract: re-read ONE posting from its own board.

    Separate from `Provider` because a structural protocol has no optional members, and most
    providers have no per-posting read worth the name. `postings refetch` is its only caller.

    Returns None when the board no longer serves the posting (a 404, or absent from the
    listing it was looked up in) — a report line, never a close. Raises `FetchFailure` for any
    other fetch failure and `ValueError` for a payload it cannot parse.
    """

    name: str

    def board_url(self, slug: str) -> str: ...

    def fetch_posting(
        self, fetcher: Fetcher, slug: str, provider_posting_id: str
    ) -> RawPosting | None: ...


class RefetchUnsupported(Exception):
    """This provider has no `fetch_posting`. Typed at the seam, so a caller cannot mistake a
    provider it cannot re-read for a posting the board no longer lists."""


def posting_refetcher(provider: Provider) -> PostingRefetcher:
    """`provider` as a `PostingRefetcher`, or `RefetchUnsupported` — never a silent skip."""
    if not isinstance(provider, PostingRefetcher):
        raise RefetchUnsupported(f"provider {provider.name!r} has no per-posting refetch")
    return provider
