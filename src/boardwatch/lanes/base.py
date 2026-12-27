"""The Lane protocol (JD-acquisition spec §4.1, §4.2).

A lane is NOT a seventh Provider, for two verified reasons: the provider registry test
asserts set EQUALITY against the six names, and fixture rule R13 requires a flat pinned
fixture dir per registered provider in both directions. A lane also does not fit the
protocol — `Provider` declares board_url / fetch_board / healthcheck and no fetch_posting,
and `registry` duck-types five further undeclared members.

What a lane does instead is return the same `BoardSnapshot` that a provider returns, so it
reuses `scan.apply.apply_board` and inherits every persistence invariant rather than
restating them.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol, get_args

from boardwatch.core.models import BoardSnapshot, ListingGate, RawPosting
from boardwatch.core.politeness import Fetcher, FetchFailure
from boardwatch.core.settings import Settings
from boardwatch.lanes.facets import LaneFacets
from boardwatch.lanes.outcomes import AcquisitionTally
from boardwatch.store.seed_queries import LaneSeed, SeedReader


def lane_snapshot(postings: list[RawPosting], url: str) -> BoardSnapshot:
    """The only sanctioned way to build a lane's snapshot. Always `partial`.

    **THE INGEST PRECONDITION: a lane body must be the EMPLOYER's own text** (D-406). Not the
    aggregator's rendered page, not its site chrome, and above all not its own derived labels.
    job-apps' jobright records stored jobright's PAGE — page title, `SIGN IN JOIN NOW`,
    `Apply on Employer Site` and jobright's own `H1B Sponsor Likely` verdict — inside what
    boardwatch then freezes as the JD. `work_auth` is a blocker family and `INELIGIBLE` must
    carry a quoted span from the frozen JD, so an `ineligible(work_auth)` quoting that label
    would present a third party's GUESS as the employer's stated requirement: a keystone
    violation with a real span behind it, which is the one shape the evidence chain cannot
    detect after the fact. Every control in `lanes/quality.py` above the precondition passes
    such a body — it is long, structured, and its declared role family matches the listing.

    The precondition is `lanes.quality.require_employer_body`, and it is ENFORCED at
    `eligibility.preflight`, the seam where a stored body actually becomes an eligibility
    input. Deliberately not enforced HERE, and the reason is the standing quarantine rule: a
    body refused at ingest is never written, and a posting that was never written cannot
    re-enter — that is a drop, not a quarantine, and a false positive would cost a real job
    with no way back. What a lane owes this function is a body it can attribute to the
    employer; what the store owes the lane is that a body it cannot is HELD rather than judged
    or discarded (`store/quarantine_queries.py`).

    `partial` rather than `complete` is load-bearing, not conservative: `_process_missing`
    runs on `complete` only, and `BoardSnapshot` permits an EMPTY `complete`, which sets
    `effective = frozenset()` and marks every open posting of that company missing — two
    consecutive such scans close them all (`CLOSE_AFTER_MISSES = 2`). A lane never
    enumerates a whole board, so it can never make that claim truthfully.

    `listed_ids` stays empty for the same reason. `_reset_listed_but_unrefreshed` returns
    immediately on an empty set, which is the correct behaviour here; a non-empty set would
    assert an enumeration the lane did not perform.

    The coverage fields stay None. `board_reported_total` must never be backfilled from
    `len(postings)` — D-271 records that an unfailable ratio is worse than no ratio.
    """
    return BoardSnapshot(status="partial", postings=postings, url=url)


@dataclass(frozen=True)
class LaneCompanySnapshot:
    """One company's postings from this lane, keyed the way `apply_board` can be reached.

    `apply_board(engine, snapshot, company_id, run_id)` takes a `company_id`, and the only
    route to one is `(provider, slug)` — `companies` is UNIQUE(provider, slug), which is
    what `queries.upsert_watch` and `queries.get_watched_companies` both key on. A display
    name cannot get there, so grouping a lane's postings by name is the wrong granularity
    twice over: an employer with two boards yields ONE name-grouped snapshot, which applied
    against one `company_id` writes the other board's postings under the wrong company,
    where they can never converge and close after two misses; and one employer whose name
    varies across aggregator listings yields several snapshots for one row.

    This is the same identity `admission.CompanyBudget` charges against, and the same pair
    `dereference.parse_posting_target` already recovers from a posting URL.

    `name` is the employer's DISPLAY name, and it rides alongside the identity rather than
    standing in for it. It is what `queries.upsert_lane_company` writes into `companies.name`,
    which the funnel's leads table, the morning artifact and every rendered lead read. Required
    rather than defaulted: a lane that cannot name an employer should say so by falling back to
    something it can evidence — hiring.cafe uses `board_token` when
    `enriched_company_data.name` is blank — not by silently inheriting a placeholder from this
    dataclass, where no reader could tell the two apart.
    """

    provider: str
    slug: str
    name: str
    snapshot: BoardSnapshot
    # Turn watching ON for this company when the lane applies it. Default OFF, which is what
    # every lane but a secondhand one wants: `queries.upsert_lane_company` stores a lane company
    # `watched=False` (D-285) because `scan/coordinator` appends `unknown provider` for a watched
    # row whose provider it cannot scan. A lane sets this True ONLY for a company on a provider the
    # scanner DOES know — an Indeed tier-1 convergence onto a supported board — so the scan then
    # fetches the employer's real JD and drains the secondhand body this lane wrote (D-414(a)).
    # A True here can only turn watching on; `upsert_lane_company` never unwatches on this flag.
    watch: bool = False


#: Why a lane requested nothing for a search this run: the tenant data it searches with is
#: undeclared, so that search is inert rather than run on a built-in default (DESIGN-T183).
LaneNotAttemptable = Literal[
    # The profile declares no `target_countries`, so a country-scoped search has no country.
    "no_target_countries",
    # `lane_github_lists` is empty, so there is no public list to discover seeds from.
    "no_lists",
    # A declared target country the source has no site for, so it cannot be searched there.
    "unsupported_country",
]

NOT_ATTEMPTABLE: tuple[str, ...] = get_args(LaneNotAttemptable)


class UnknownNotAttempted(ValueError):
    """Raised at construction for a `NotAttempted` reason outside the closed catalog."""


@dataclass(frozen=True)
class NotAttempted:
    """One part of the tenant's search nothing was requested for, and why: a declared country the
    source does not serve, or a source list that is not configured. A NOTE, not an abstain -- the
    lane may still have made every other request -- so it rides beside `LaneResult.not_attemptable`,
    which is set only when the lane requested nothing at all. Renders `reason` or `reason:subject`.
    """

    reason: LaneNotAttemptable
    subject: str = ""

    def __post_init__(self) -> None:
        if self.reason not in NOT_ATTEMPTABLE:
            raise UnknownNotAttempted(f"unknown not-attempted reason: {self.reason!r}")

    def __str__(self) -> str:
        return f"{self.reason}:{self.subject}" if self.subject else self.reason


SearchEnd = Literal[
    # The search ran to its end: a last page, a page adding no new id, or the page ceiling. The
    # ceiling is not a member of its own -- `LaneResult.search_pages` already says it.
    "ended",
    # The first page answered with nothing in it. One facet doing so is a profile-data matter;
    # every facet doing so is the outage the lanes' all-empty check raises on.
    "first_page_empty",
    # The first page failed, so the search produced nothing. Carries its cause.
    "first_page_failed",
    # A LATER page failed and the pages before it were kept. Carries its cause. Without this a
    # search the host cut short reports the same depth as one whose results ran out.
    "later_page_failed",
]

SEARCH_ENDS: tuple[str, ...] = get_args(SearchEnd)
_FAILED_ENDS: frozenset[str] = frozenset({"first_page_failed", "later_page_failed"})

# The exception class that ended a failed search, as data. `search_page_error` is each lane's own
# `SearchPageError`: the page answered and carried nothing usable.
SearchFailure = Literal["fetch_failure", "search_page_error"]

SEARCH_FAILURES: tuple[str, ...] = get_args(SearchFailure)


class UnknownSearchOutcome(ValueError):
    """Raised at construction for a `SearchOutcome` outside the closed catalog."""


@dataclass(frozen=True)
class SearchOutcome:
    """How one search ENDED, which `search_pages`' depth alone cannot say.

    `failure` is set exactly when the search failed, and `status_code` only when that failure was
    a `FetchFailure` carrying one. Both are taken from the exception at the raise site
    (`failed_search`), never parsed back out of its message.
    """

    end: SearchEnd
    failure: SearchFailure | None = None
    status_code: int | None = None

    def __post_init__(self) -> None:
        if self.end not in SEARCH_ENDS:
            raise UnknownSearchOutcome(f"unknown search end: {self.end!r}")
        if self.failure is not None and self.failure not in SEARCH_FAILURES:
            raise UnknownSearchOutcome(f"unknown search failure: {self.failure!r}")
        if (self.failure is not None) != (self.end in _FAILED_ENDS):
            raise UnknownSearchOutcome(
                f"a search ending {self.end!r} cannot carry failure {self.failure!r}"
            )
        if self.status_code is not None and self.failure != "fetch_failure":
            raise UnknownSearchOutcome("only a fetch failure carries a status code")


def failed_search(end: SearchEnd, exc: Exception) -> SearchOutcome:
    """The outcome for a search that `exc` ended, its cause read off the exception's type.

    Callers pass what their `except (FetchFailure, SearchPageError)` caught. Every lane's
    `SearchPageError` is a `ValueError`; anything else is outside the catalog and raises.
    """
    if isinstance(exc, FetchFailure):
        return SearchOutcome(end, "fetch_failure", exc.status_code)
    if isinstance(exc, ValueError):
        return SearchOutcome(end, "search_page_error")
    raise UnknownSearchOutcome(f"not a search failure: {type(exc).__name__}")


@dataclass(frozen=True)
class SecondTry:
    """What asking a refused request once more brought (T552).

    Beside the tally and never in it: the tally counts each ad once, by how it ended, so an ad
    the second try got is a plain `body_fetched` there. `ads_refused` is the ads worth asking
    again, so `ads_refused - ads_asked` is what was left untried.
    """

    ads_refused: int = 0
    ads_asked: int = 0
    ads_got: int = 0
    searches_asked: int = 0
    searches_got: int = 0


@dataclass(frozen=True)
class LaneResult:
    """What one lane collected, plus how deep it read to collect it.

    `search_pages` is `(search url, pages fetched)` per search this lane made, and it exists
    because a posting count cannot tell a facet that RAN OUT of results from one that was
    TRUNCATED by the page ceiling. Both report fewer postings than the ceiling allows; only the
    first is benign, and the second is reach the run silently left on the table. Empty -- never
    absent -- for a lane that makes no search at all, which is honest: the job-apps lane reads a
    local directory, so it has no page count to report rather than a page count of one.
    """

    snapshots: tuple[LaneCompanySnapshot, ...]
    tally: AcquisitionTally
    search_pages: tuple[tuple[str, int], ...] = ()
    # How each search in `search_pages` ENDED, index for index -- not keyed by URL, because
    # Indeed repeats one URL for every facet. Empty -- never absent -- for a lane that makes no
    # search, or one that does not report it (LinkedIn has no late-failure concept).
    search_outcomes: tuple[SearchOutcome, ...] = ()
    # `None` for a lane that never asks a refused request twice, which is all but LinkedIn.
    second_try: SecondTry | None = None
    # Set when tenant data this lane searches with is undeclared, so nothing was requested for
    # it, and why. Without it an inert search returns an empty result that reads as a quiet day.
    # `None` when the lane had everything it searches with.
    not_attemptable: LaneNotAttemptable | None = None
    # Every PART of the search nothing was requested for, whether or not the lane requested
    # anything else (T188b): a mix of served and unserved countries searches the served ones and
    # names the rest here. Empty -- never absent -- when nothing was left out.
    not_attempted: tuple[NotAttempted, ...] = ()
    # Posting URLs this lane FOUND and cannot resolve itself, for `lane_seeds`. RETURNED rather
    # than written, and that is the whole point: `collect` runs in a fetch worker while
    # `apply_board` is the pipeline's single writer, so a lane that wrote its own seeds would be
    # a second writer on one SQLite store — the exact thing the fetch/apply split exists to
    # prevent. The runner persists these in the serial apply phase, where the `run_id` they are
    # attributed to is already in hand.
    #
    # Empty — never absent — for a lane that discovers no seeds, which is most of them.
    discovered_seeds: tuple[str, ...] = ()
    # `(seed id, resolved)` for every seed this lane TRIED, for the same reason and by the same
    # route. Whether each entry MOVES the retirement ceiling is the runner's call, not a property
    # of this list: a resolved-but-unapplied seed and a redundant alias (`uncharged_resolved`) are
    # recorded here yet NOT charged. When it is charged, the counter answers "how much work has this
    # seed cost", which is the question its cost bound is about.
    #
    # A resolver that returns seeds it consumed but forgets to list them here retries them
    # forever at one request each, so this is the drain, and it is not optional for a lane that
    # reads `LaneContext.pending_seeds`.
    seed_attempts: tuple[tuple[int, bool], ...] = ()
    # Seed ids in `seed_attempts` that RESOLVED WITHOUT A PHYSICAL GET, so the runner must close
    # them (`resolved_at`) WITHOUT charging the retirement ceiling. The one producer today is a
    # redundant alias: two seed URLs naming one posting, where the first resolved and the rest name
    # a posting this run already produced. Separate from `seed_attempts` because "did it resolve"
    # and "did it cost a request" are two independent facts about one seed; folding a redundant
    # alias's free closure into a charged attempt is the leak this field exists to stop. Empty --
    # never absent -- for a lane that spends a request on everything it resolves.
    uncharged_resolved: tuple[int, ...] = ()
    # Seed url + short repr for every seed whose resolver raised an UNEXPECTED exception -- a real
    # code defect (KeyError/TypeError/`RawPosting` validation/...), NOT a content outcome and NOT a
    # typed fetch failure, both of which are already classified into the acquisition tally. Carried
    # out rather than swallowed so the runner can report them as a VISIBLE lane error: recording
    # such a crash as `extracted_empty` would disguise the defect and age a real seed out on a
    # false claim. Empty -- never absent -- for a run in which nothing crashed the resolver.
    resolver_errors: tuple[str, ...] = ()
    # Seed URLs a PRODUCER dropped as MALFORMED before they could become a `discovered_seeds` entry:
    # a value that failed `is_seedable_url` (bad scheme/host/port, a control char, an IP literal, a
    # multi-dot host). Distinct from `resolver_errors` (a resolver CRASH) and from the write point's
    # `unroutable` refusal (a malformed URL that DID reach `record_seeds`): a producer that silently
    # `continue`s past a malformed candidate makes that defect invisible past the write path -- the
    # absent-versus-zero confusion the acquisition tally exists to prevent -- so it is carried out
    # for the runner to surface. The ORDINARY "resolves to a known board / names no vendor this lane
    # resolves" case is NOT carried here -- only a malformed URL -- so this never turns a quiet
    # no-vendor day into noise. Empty -- never absent -- for a run whose producers emitted none.
    refused_seeds: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.search_outcomes and len(self.search_outcomes) != len(self.search_pages):
            raise ValueError(
                f"{len(self.search_outcomes)} search outcomes for {len(self.search_pages)} "
                "searches: they must align index for index"
            )

    @property
    def degraded_under_paging(self) -> bool:
        """EVERY one of several searches failed after its first page.

        One search losing a later page says nothing about the host; all of them doing so is the
        host degrading under paging, and the runner reports it. More than one is required: with a
        single search "every" and "one" are the same statement.
        """
        return len(self.search_outcomes) > 1 and all(
            outcome.end == "later_page_failed" for outcome in self.search_outcomes
        )


def _no_seeds(
    *,
    hosts: frozenset[str],
    host_suffixes: frozenset[str] = frozenset(),
    max_attempts: int,
    limit: int,
) -> tuple[LaneSeed, ...]:
    """The default `SeedReader`: no backlog, for a lane that resolves no seeds.

    A module-level function rather than a lambda so the default is importable and a test can
    assert a lane got THE default rather than something that merely behaved like it.
    """
    return ()


class PostingSlugReader(Protocol):
    """(provider, posting ids) -> `{posting id: stored company slug}` for the ids already stored.

    How a lane asks whether a job it holds is one the store already has under that provider's
    provider-wide posting id (`queries.posting_slugs`), without holding a `Connection` -- the
    runner supplies it for the reason it supplies `CompanyAdmission` and `SeedReader`.
    """

    def __call__(self, provider: str, posting_ids: Collection[str]) -> Mapping[str, str]: ...


def no_stored_postings(provider: str, posting_ids: Collection[str]) -> Mapping[str, str]:
    """The default `PostingSlugReader`: nothing is stored, for a lane that asks no such question."""
    return {}


class CompanyAdmission(Protocol):
    """(provider, slug) -> may this lane spend requests on that company.

    The runner supplies it: the decision needs a store connection to tell an already-known
    company from a new one, and `admission.CompanyBudget` says in its own docstring that it
    cannot make that call.

    `tier1` is the one thing only the LANE knows, which is why it is passed IN rather than
    inferred. A lane whose admissions are opposite in kind — Indeed's tier-1 convergence onto a
    supported employer board against its tier-2 aggregator row (D-452), LinkedIn's top employers
    against the rest (D-829) — declares which it is asking about, and the runner charges it
    against whichever bound that tier has. Defaulted
    `False`, so every single-tier lane goes on calling `admits(provider, slug)` unchanged and
    lands on the lane's own cap exactly as before. A `Protocol` rather than a `Callable` alias
    only because a keyword argument cannot be spelled in one.
    """

    def __call__(self, provider: str, slug: str, *, tier1: bool = False) -> bool: ...


class Lane(Protocol):
    name: str

    def collect(self, fetcher: Fetcher, admits: CompanyAdmission) -> LaneResult:
        """Collect this lane's postings, asking `admits` before spending on a company.

        `admits` MUST be called exactly once per distinct `(provider, slug)`, never once per
        posting. The per-run cap counts companies, so a per-posting call would charge one
        employer's four listings against four slots; and the answer is a property of the
        company, so re-asking cannot change it, only make the refusal report lie.

        The call also has to come BEFORE the bodies are fetched, which is why the predicate
        is passed in rather than applied to the result: a body costs one request per posting,
        so a runner that filters a finished `LaneResult` has already paid for everything it
        is about to discard.
        """
        ...


@dataclass(frozen=True)
class LanePreference:
    """What a lane that finds more ads than it may open should open first (T546, D-829).

    Questions only: the rules are the ranker's and the owner's, and the runner hands them in
    (`pipeline.lane_preference`), so no employer and no job title is written into a lane. An ORDER
    and never a filter: the last ad in it is still opened when requests are left. The default
    prefers nothing, which leaves every ad where the search put it.
    """

    #: Asked with the employer's name as the ad shows it.
    top_employer: Callable[[str], bool] = lambda _name: False
    #: Whether a job title, or a search term, says the job is for someone starting out.
    entry_title: Callable[[str], bool] = lambda _title: False
    #: Why the ranker would turn the ad down unread, or None.
    turned_down: ListingGate = lambda _title, _locations, _remote_policy: None

    def place(self, title: str, employer: str, locations: Sequence[str]) -> tuple[bool, bool, bool]:
        """Where an ad stands in line; the lowest is first.

        Last, whoever the employer is, one the ranker turns down by its title or place. Then the
        top employers, and within each group the titles that say entry level.
        """
        return (
            self.turned_down(title, locations, "unknown") is not None,
            not self.top_employer(employer),
            not self.entry_title(title),
        )


@dataclass(frozen=True)
class LaneContext:
    """Everything one run can hand a lane factory, so the registry stays one row per lane.

    This exists to remove a named wart. Before it, `LaneFactory` was `Callable[..., Lane]` —
    `...`, so mypy checked no call site at all — and `_run_lanes` carried
    `if name == LinkedInLane.name:` to pass that one factory a `rotation_index` keyword nothing
    else took. Every lane that needed a value the previous ones did not would widen the signature
    again and add a branch beside it, which is a shared registration surface that every
    concurrent lane build has to edit and therefore conflict on.

    A frozen dataclass instead: a new lane that needs a new per-run value adds a FIELD here and
    reads it, and no existing FACTORY moves. `LaneFactory` becomes `Callable[[LaneContext],
    Lane]`, which mypy can actually check.

    **Not "nothing moves".** `_run_lanes` constructs the context and must supply any field
    without a default, so it is edited once per such field — one line in one place, against a
    keyword added to one factory signature plus an `if name == ...` branch beside it, which is
    what the registry had before and what every concurrent lane build had to conflict on.

    `rotation_index` is required and has NO DEFAULT, carried over verbatim from
    `_linkedin_lane`'s own reasoning: a default of 0 is a silent-zero path — every caller that
    forgot to pass one would draw the same cells of the hub matrix forever, the rotation would
    never advance, and no test would go red, because the lane would still fetch, still report and
    still look correct. Required means the one caller with a run row to derive it from has to
    produce it.

    **`run_id` is deliberately NOT here.** Every store write a lane causes happens in the serial
    apply phase, which already holds it; carrying a second copy into the fetch workers would
    invite a lane to write directly, which is what `discovered_seeds` and `seed_attempts` exist
    to make unnecessary.

    Frozen only against REBINDING — `Settings` is a pydantic model with mutable container fields,
    so this is not a defence against a factory that reaches into `settings` and mutates a dict.
    Nothing does, and the honest statement of what freezing buys is: registry ORDER cannot change
    which context object a later factory receives.
    """

    settings: Settings
    facets: LaneFacets
    rotation_index: int
    # The watched companies a per-company search cell may name, in the store's own order
    # (`queries.watched_company_names`). Here for the same reason `facets` is: it comes from the
    # STORE, and a lane that reached in for its own employer list would be both untestable and
    # the one place a hardcoded company could hide.
    #
    # Defaulted to EMPTY, which yields no cells at all, so the four lanes that build none are
    # unaffected and no test of them had to move. Empty is also the honest reading for a store
    # with no watched boards: ask nothing, rather than fail.
    watched_companies: tuple[str, ...] = ()
    # The profile's `target_countries` (ISO-3166 alpha-3), for a country-scoped search. From the
    # STORE for the reason `facets` is. Empty is UNDECLARED, and a lane that needs a country
    # reports itself `not_attemptable` on it rather than choosing one.
    target_countries: tuple[str, ...] = ()
    # How a lane READS `lane_seeds`, without ever holding a `Connection`. The runner owns the
    # connection and supplies this closure, exactly as it supplies `CompanyAdmission` — and for
    # the same recorded reason: the decision needs store access, and a lane opening its own
    # engine would be a second writer's worth of risk taken for a read.
    #
    # Defaulted to a reader that returns nothing, so the three lanes that resolve no seeds are
    # unaffected and no test of them had to move. The default is EMPTY rather than raising:
    # a lane is additive breadth, and a resolver handed no backlog must report that it found
    # nothing, not fail the run.
    pending_seeds: SeedReader = field(default=_no_seeds)
    # Which of a lane's provider-wide posting ids the store already holds, and under which company
    # slug (`PostingSlugReader`). Read by the job-apps lane for its LinkedIn records, which carry
    # the job id and no LinkedIn company slug. Defaulted to a reader that finds nothing, so every
    # lane that never asks is unaffected.
    stored_posting_slugs: PostingSlugReader = field(default=no_stored_postings)
    # What to open first, for a lane that pays one request per ad and finds more than it may open.
    preference: LanePreference = field(default=LanePreference())
