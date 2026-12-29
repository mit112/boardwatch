"""Is this posting still real? (P6 item 6.)

**Liveness is never cached; verdicts always are.** A verdict is a judgement about a frozen JD
and stays true as long as the JD does; liveness is a fact about the outside world at the moment
you ask, and a stored answer is wrong the instant the requisition closes. So nothing here writes
to the store, and a `dead` result does not flip `postings.status` for a posting the scanner can
reach — that column is the scanner's, derived from board-listing absence over
`CLOSE_AFTER_MISSES` complete scans, and a probe that overwrote it would let one 404 from a
flaky CDN close a live posting for good. A dead lead is dropped from the run that found it, and
the next run asks again.

**That contract is NARROWED, not repealed, by D-325, and the narrowing is exactly one clause
wide.** It rested on a premise that is false for part of the corpus: that `postings.status` has
a working owner. For a posting whose company is `watched = 0` it does not. `_process_missing`
(`scan/apply.py`) is the only writer of `status='closed'`, it runs on `complete` snapshots only,
`lanes/base.py::lane_snapshot` is always `partial`, and an unwatched company is never revisited
by the scan coordinator — so those rows are open for ever and "still open" is indistinguishable
from "unverifiable" (D-314). A lane re-acquires by SEARCH, so absence can never be evidence for
them either; age-based and missed-run closing were both measured and rejected.

So for `watched = 0` postings, and ONLY those, a `refetch_gone` — never
`refetch_gone_after_redirect`, never `refetch_error` — is allowed to increment a strike counter
of its own (`postings.death_strikes`, never `consecutive_missing`), and two strikes in different
runs close the posting. That mirrors `CLOSE_AFTER_MISSES = 2` exactly, and an `alive` probe or
any positive listing clears the counter. `pipeline/death_probe.py` owns that mechanism and
carries the full reasoning; this module still decides only what a status code MEANS — plus, since
T382, one stored-board judgement (`board_closed`: a watched board's own row closed for the
posting its URL names, read from the store rather than any HTTP answer) — and still writes
nothing itself. The measured sensitivity is 6.7% (4 of 60 postings the scanner had proved
closed), so the narrowing resolves a small fraction of D-314 and closes none of the rest.

**`pipeline/liveness.py::check_leads` is untouched by that narrowing** — the shortlist probe
still reads URLs and writes nothing, ever. One 404 against a lead withholds it from this run;
`death_probe.strike_from_shortlist` then counts the answer under the same narrowings (D-665).

**Fail-open is the whole design.** The cost of treating a dead posting as alive is one wasted
résumé; the cost of treating a live posting as dead is a job the user never sees and cannot
know they missed. Only an explicit gone-status earns `dead`. Everything else — a timeout, a refused
connection, a 403 from a bot-blocker, a 500, a redirect to a careers homepage, a posting with no
URL at all — is `unknown`, and `unknown` is served.

**"Explicit" means the stored URL itself answered gone, not something it was redirected to.**
`Fetcher` is built with `follow_redirects=True`, so a 404 can arrive from a *different* resource
than the one asked about: an employer migrating ATS points old links at a new host whose
deep-link path 404s while the requisition is live at the new URL, and the chain reports a bare
404 with no trace of the hop. Classifying that as `dead` would withhold live leads — the exact
failure this module exists to prevent — so a gone-status reached through a redirect is
`unknown`, under its own signal so the case stays auditable rather than merging into the
transport-error bucket. A redirect that ends in success needs no special handling: it is served
either way.

**Workday is asked through its CXS endpoint, not its page.** Every closed Workday requisition
measured still answered HTTP 200 on its page (0 of 37, D-325), so a page probe there can only
ever say `alive` — and on the death-probe path that RESETS earned strikes. The posting's JSON
endpoint answers an unposted requisition with a 403 naming error `S22` and a removed one with a
404, and `verdict_for_workday_cxs` reads exactly those (`workday_unposted`, `refetch_gone`). A
bare 403 stays `unknown`: it is the body code, not the status, that is the evidence.

**LinkedIn is asked through its guest `jobPosting` endpoint, not its job-view page** (D-653). The
page answers 200 for a closed job, which is why 0 of 7,106 `linkedin` rows had ever closed. The
endpoint's top card carries the class `closed-job__flavor--closed` on a closed job and a title
without it on an open one, and a removed job answers 404 with no body (T467, `refetch_gone`).
`verdict_for_linkedin_guest` reads only the top card, which the endpoint serves before the job
description, so nothing an employer writes in a description can match. This is a class in
LinkedIn's own markup, not a phrase in a JD, so the catalog rejected below does not apply to it.

**SmartRecruiters, Eightfold and ADP are asked through the resource that differs between a posted
and an unposted requisition** (D-684), each only after same-host known-open and known-closed
controls from at least two tenants (`tests/unit/provider_liveness_controls/*.json`):
`smartrecruiters_inactive` is the posting API's JSON `active: false` on the exact id,
`eightfold_unposted` the tenant's `position_details` 404 carrying its `Position not found` body,
`adp_unposted` the requisition resource's exactly-empty object. Each reads fields, never a phrase,
and a wall, a CDN 404 or a looser shape is `unknown`. Dayforce did not meet the bar and has no
rule: its closed phrase sits in the i18n store of EVERY page, open ones included.

**What is deliberately NOT here: a closed-phrase catalog.** `PROGRAM.md` item 6 names "a saved
body containing a closed phrase" as the AUTHORITATIVE signal, inherited from job-apps, which
scraped HTML pages. boardwatch reads structured ATS APIs, and every provider assembles
`body_text` **only from employer-authored description fields of a JSON payload** — one field for
greenhouse (`content`), ashby (`descriptionHtml`), workable and workday; three joined for lever
(`descriptionPlain`, `lists`, `additionalPlain`); three for smartrecruiters (`jobDescription`,
`qualifications`, `additionalInformation`). No provider ever sees the rendered careers page, so
page chrome — the "this posting is no longer accepting applications" banner a scraper would
read — is structurally incapable of reaching that column.

What *can* reach it is an employer writing closure-shaped prose inside the JD, and that is
exactly what the measurement found. Against the live corpus 2026-08-10 a nine-phrase candidate
catalog matched 11 of 23,455 open postings and **every one of the 11 was a false positive**: two
Workday boilerplate conditionals ("If the job posting is no longer available then all roles have
been filled"), one location restriction ("we are not accepting applications of candidates
outside of New York"), and eight job descriptions for roles that handle purchase requisitions.
Shipping that catalog as authoritative would have suppressed 11 live leads to catch none.
Re-derive it with:

    sqlite3 "file:$DB?mode=ro" "select count(*) from postings where status='open'
      and lower(body_text) like '%no longer accepting%'"   -- and the other eight phrases

One provider does expose a native liveness flag: `providers/smartrecruiters.py` drops a posting
whose detail payload says `active is False`. That is what "authoritative" would look like on an
API corpus — but it is **not** coverage for this gate, and the difference matters. It fetches
detail payloads only for postings NOT already in the store, and only within `detail_fetch_budget`,
so for the entire population liveness is about — postings already stored and being ranked — the
flag is never re-read. It is a first-discovery filter on 1 of 6 providers, not a liveness check.

**One narrow exception, by host (D-751): a careers page's own chrome, measured on that host.** The
rejection above is of phrases matched in `body_text`, which an employer writes. `page_marked_closed`
reads the employer SITE's rendering of a job page, on a host in `PAGE_CLOSED_MARKERS` after a split
against that host's own open and closed pages, and never touches `body_text`. Each host names exact
markup a closed page carries, markup only an open page carries (its presence vetoes), and the
not-found page an unknown id is redirected to.

**An ordinary careers page is read for its own answer too (D-800).** Read by status alone, a page
that says "this position has been filled" with a 200 was `alive` and cleared earned strikes. Of 867
pages behind the standing leads (2026-12-23), the four rules in `verdict_for_job_page` and
`verdict_for_moved_page` found 43 dead that the status alone served; a browser showed none of them
as an open job. A page that carries `JobPosting` data with a title is open whatever its words
are: 22 open pages held a "has been filled" line in their template. The one thing read before that
data is an address: a host's own page for a job that is gone (`_sent_to_gone_page`, D-832).
Phenom sites hold it with no data in the raw page, so their words are never read; they answer a
closed job 410.

**One stored-board exception (T382): a watched board's own row.** `jobs.northropgrumman.com`
answers the same 200 shell for a closed job, an unknown id and a live one, so its page can
never answer; it is a watched Eightfold board that closes its own postings through its listing.
For the exact shape `https://<host>/careers/job/<digits>` where `<host>` is a watched
`eightfold` company's slug and `<digits>` its `provider_posting_id`, the STORE answers instead
(`board_closed`, `pipeline/liveness.py::engine_board_status`): closed is `dead`, open is
`unknown` (the listing is not a fresh sighting), and — guarded by that board's latest
`complete` scan with `detail_deferred = 0` — a closed row whose job has since reappeared but
was deferred by the detail budget reads `unknown`, never `dead`. No network is asked, and
nothing here writes: the lookup is read-only, and any fault in it reads `unknown`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from urllib.parse import parse_qs, unquote, urlsplit

from boardwatch.core.html_text import html_to_text

# Closed and ordered by confidence. `dead` is the only verdict that withholds a lead, and only
# an explicit gone-status produces it (see SIGNALS). Adding a verdict is a catalog edit, never a
# bucket invented at a call site.
VERDICTS: tuple[str, ...] = ("alive", "dead", "unknown")

# Closed catalog of why. Typed at the decision site so nothing downstream classifies a liveness
# outcome by string-matching a message.
# A run that was not probed produces no `Liveness` at all — the pipeline reports it through
# `checked is None`, so there is deliberately no `not_probed` member here. A catalog entry
# nothing emits is a bucket that cannot be audited.
SIGNALS: tuple[str, ...] = (
    "refetch_gone",  # a 404/410 from the URL asked about — yields `dead`
    "workday_unposted",  # Workday's CXS 403 naming error S22 — yields `dead`
    "oracle_unposted",  # Oracle HCM's detail resource answering an empty `items` — yields `dead`
    "linkedin_closed",  # LinkedIn's guest top card marked closed — yields `dead`
    "linkedin_not_accepting",  # LinkedIn's guest top card with no way to apply — yields `dead`
    "smartrecruiters_inactive",  # SmartRecruiters' posting API `active: false` — yields `dead`
    "eightfold_unposted",  # Eightfold's position_details 404 `Position not found` — yields `dead`
    "adp_unposted",  # ADP's requisition resource answering an empty requisition — yields `dead`
    "page_marked_closed",  # a `PAGE_CLOSED_MARKERS` host's page marked closed — yields `dead`
    "apple_unposted",  # a jobs.apple.com detail page with no `jobDetails` data — yields `dead`
    "greenhouse_unposted",  # Greenhouse's job resource 404 `Job not found` — yields `dead`
    "board_closed",  # a watched board's stored row for this posting is closed — yields `dead`
    # The next five are an ordinary careers page's (or Indeed's) own answer (D-800) — all `dead`.
    "page_gone_after_redirect",  # a 404/410 from where the job page sent us
    "page_not_found_url",  # sent to an address that names itself the site's not-found page
    "page_says_closed",  # a line of the page says the job is closed, and it carries no job data
    "page_sent_to_list",  # sent to the site's list, front, search or error page instead
    "indeed_expired",  # Indeed's API answers `expired` for the ad, or no longer knows it
    "refetch_gone_after_redirect",  # gone, but a different URL said so — served
    "refetch_ok",
    "refetch_error",
    "no_url",
)

# Which verdict each signal carries. The pair is fully determined, so an inconsistent
# combination is a construction bug, not a state the rest of the system should have to handle:
# `Liveness(1, "dead", "refetch_error")` would otherwise build happily and withhold a timed-out
# posting, silently inverting the fail-open direction with every catalog membership check
# passing. Enforced in `__post_init__` for that reason.
SIGNAL_VERDICTS: dict[str, str] = {
    "refetch_gone": "dead",
    "workday_unposted": "dead",
    "oracle_unposted": "dead",
    "linkedin_closed": "dead",
    "linkedin_not_accepting": "dead",
    "smartrecruiters_inactive": "dead",
    "eightfold_unposted": "dead",
    "adp_unposted": "dead",
    "page_marked_closed": "dead",
    "apple_unposted": "dead",
    "greenhouse_unposted": "dead",
    "board_closed": "dead",
    "page_gone_after_redirect": "dead",
    "page_not_found_url": "dead",
    "page_says_closed": "dead",
    "page_sent_to_list": "dead",
    "indeed_expired": "dead",
    "refetch_gone_after_redirect": "unknown",
    "refetch_ok": "alive",
    "refetch_error": "unknown",
    "no_url": "unknown",
}

# HTTP statuses that mean the resource is gone, as opposed to merely unavailable to us.
# 404 and 410 ONLY. Not 403: measured 2026-08-10, `pinterestcareers.com` answers 403 to an
# unfamiliar user agent for a posting that is perfectly live, so treating it as gone would
# silently blacklist whole employers. Not 5xx: a server having a bad minute says nothing about
# the requisition.
GONE_STATUSES = frozenset({404, 410})

# The `errorCode` Workday's CXS endpoint names in a 403 body for a requisition that has been
# unposted (measured: `{"errorCode":"S22","httpStatus":403,"message":"permission denied",...}`).
# A 403 WITHOUT it stays `unknown`, for the bot-blocker reason above.
WORKDAY_UNPOSTED_CODE = "S22"

# The class LinkedIn's guest `jobPosting` endpoint puts on the top card of a closed job (measured
# 2026-10-30, D-653: on all 40 jobs whose logged-in page read "No longer accepting applications",
# and 0 false deaths in 109 open controls; the 2 of those it marked had really closed). Matched as a
# class token inside a `class` attribute, never as text.
LINKEDIN_CLOSED_CLASS = "closed-job__flavor--closed"
_LINKEDIN_CLOSED = re.compile(
    rb"""class\s*=\s*["'](?:[^"']*\s)?"""
    + re.escape(LINKEDIN_CLOSED_CLASS).encode()
    + rb"""(?=["'\s])"""
)
# Present on every job's top card, open or closed. A 200 without it is not a job page at all (a
# login wall, an error shell), so it says nothing and must not clear earned strikes.
_LINKEDIN_TOP_CARD_TITLE = b"top-card-layout__title"
# The top card's place for the Apply button, holding nothing but whitespace and comments: the job
# reads "Not currently accepting applications" when signed in, which the guest page never says
# (T566, D-842). The EMPTY element is the evidence, never a missing button: if LinkedIn renames the
# element or its buttons this stops matching and the job reads as it did before, so a redesign
# cannot close every LinkedIn lead.
_LINKEDIN_NO_APPLY = re.compile(
    rb"""<div\b[^>]*\bclass\s*=\s*["'](?:[^"']*\s)?top-card-layout__cta-container(?=["'\s])[^>]*>"""
    rb"""(?:\s|<!--(?:(?!-->).)*-->)*</div\s*>""",
    re.DOTALL,
)
# Where the job description starts: the class attribute of its section, not the bare name, which a
# title could carry as text. The top card is served before it.
_LINKEDIN_DESCRIPTION = re.compile(
    rb"""class\s*=\s*["'](?:[^"']*\s)?show-more-less-html(?=["'\s])"""
)

# The shape ADP's public requisition resource answers for a requisition that is not posted (D-684,
# measured 2026-11-09: 6 of 6 jobIds absent from two tenants' complete listings, byte-identical,
# 143 bytes). A posted requisition carries `itemID` and `requisitionTitle`. The match is the whole
# object: exactly these keys, every value an empty list, so `{}`, a wall page that parses, or any
# future field turns the answer into `unknown` instead of a death.
ADP_EMPTY_REQUISITION_KEYS = frozenset(
    {
        "postingInstructions",
        "links",
        "organizationalUnits",
        "requisitionLocations",
        "screeningRequirements",
        "sponsoredVisaTypeCodes",
    }
)

# The application's own 404 body from Eightfold's `position_details` (D-684): `{"status": 404,
# "error": {"message": "Position not found"}, ...}`. Read as fields. A CDN or WAF 404 page is not
# this body, and a bare 404 is not a death on this host (providers/eightfold.py, property 6).
EIGHTFOLD_NOT_FOUND_MESSAGE = "Position not found"

# The whole 404 body of Greenhouse's public job resource for a job its board does not post,
# measured 2026-12-12: 40 of 40 scanner-closed jobs answered it and 40 of 40 listed jobs answered
# 200 with their own id. A board that does not exist answers the same body, so a board renamed
# after the URL was stored reads as a death too; its stored URL is dead in that case as well.
GREENHOUSE_NOT_FOUND = {"status": 404, "error": "Job not found"}


@dataclass(frozen=True)
class PageClosedMarkers:
    """How one careers host's own job page says the job is gone (D-751)."""

    closed_markup: bytes  # exact markup on a closed job's page, at the job's own URL
    open_markup: bytes  # markup only an open job's page carries; present, it vetoes a death
    not_found_query: tuple[str, str] | None = None  # an unknown id is sent to `/?key=value`
    not_found_path: str | None = None  # or a job that is gone is sent to this exact path
    gone_statuses: frozenset[int] = GONE_STATUSES  # statuses that mean gone on this host
    challenge_markup: bytes | None = None  # its bot check, a 200 that says nothing of the job


# T382 part (1), D-751. `jobs.saic.com`, measured 2026-12-09 through the probe's own `Fetcher`: 8 of
# 8 stored postings last listed 09-09 to 10-14 answered 200 at their own URL with the heading and
# without `datePosted`; 4 of 4 listed 12-05 to 12-09 the reverse (and an "Apply Now" button). An id
# the site does not have is redirected twice to `/?job_not_found=true`, a 200 (also 2026-12-07).
#
# The other hosts, measured 2026-12-10 and 2026-12-12 through the same `Fetcher`, each on stored
# rows last seen long ago, rows seen that day, and pages already read as closed. No open page
# carried a closed marking and no closed page an open one:
#   jobright.ai 24 closed, 34 open; recruiting.paylocity.com 12 and 17; Taleo's three hosts (one
#   application) 25 and 13; careers.wipro.com 12 and 6; recruitingbypaycor.com 4 and 8;
#   www.indeed.com 12 and 101 (2026-12-10 only: it refuses this client more often than not, and a
#   refusal is `unknown`).
_TALEO_MARKERS = PageClosedMarkers(
    closed_markup=b'aria-label="This job has moved or is no longer available.',
    open_markup=b'JobPosting"',
)
PAGE_CLOSED_MARKERS: dict[str, PageClosedMarkers] = {
    "www.indeed.com": PageClosedMarkers(
        closed_markup=b">This job has expired on Indeed</h3>", open_markup=b'"expired":false'
    ),
    "jobright.ai": PageClosedMarkers(
        closed_markup=b">This job has closed.<",
        open_markup=b'"isDeleted":false',
        # 2 of 41 pages on 2026-12-28, one of them a job of June.
        challenge_markup=b"<title>Security check | Jobright</title>",
    ),
    "recruiting.paylocity.com": PageClosedMarkers(
        closed_markup=b'<div class="badjob">',
        open_markup=b'JobPosting"',
        not_found_path="/Recruiting/Jobs/JobNotFound",
    ),
    "phf.tbe.taleo.net": _TALEO_MARKERS,
    "phg.tbe.taleo.net": _TALEO_MARKERS,
    "phh.tbe.taleo.net": _TALEO_MARKERS,
    "careers.wipro.com": PageClosedMarkers(
        closed_markup=b'<p class="jobErrMsg">', open_markup=b"schema.org/JobPosting"
    ),
    "recruitingbypaycor.com": PageClosedMarkers(
        closed_markup=b"Sorry, this job is no longer active.",
        open_markup=b'id="gnewtonJobDescription"',
    ),
    "jobs.saic.com": PageClosedMarkers(
        closed_markup=b"<h4>This job posting is no longer active.</h4>",
        open_markup=b'"datePosted"',
        not_found_query=("job_not_found", "true"),
        gone_statuses=frozenset(),  # none was measured there, so a 404 is `unknown`
    ),
}


class UnknownLivenessVerdict(Exception):
    """Raised at the construction site, so a bad value is never recovered by string-match.

    One class, two fields, and the message names which one is wrong: a caller that catches this
    can ask, and a human reading a traceback is not told "not a verdict" about a bad signal.
    """

    def __init__(self, *, verdict: str | None = None, signal: str | None = None) -> None:
        bad = f"verdict {verdict!r}" if verdict is not None else f"signal {signal!r}"
        super().__init__(f"{bad} is not in the liveness catalog")
        self.verdict = verdict
        self.signal = signal


class ContradictoryLiveness(Exception):
    """Both fields are in the catalog, but they disagree — a distinct fault from an unknown one.

    Its own class rather than a third mode of `UnknownLivenessVerdict`, because the two need
    different answers: an unknown value means the catalog is missing an entry, a contradictory
    pair means a call site built a verdict the catalog never sanctions. Carries both fields plus
    the one the signal mandates, so a traceback says what it should have been.
    """

    def __init__(self, *, verdict: str, signal: str, expected: str) -> None:
        super().__init__(f"signal {signal!r} carries verdict {expected!r}, not {verdict!r}")
        self.verdict = verdict
        self.signal = signal
        self.expected = expected


@dataclass(frozen=True)
class LinkedInGuestObservation:
    """A guest request was made; None means no HTTP response arrived."""

    status_code: int | None


@dataclass(frozen=True)
class Liveness:
    """One posting's liveness at one instant. Carries no timestamp on purpose — a timestamp
    invites somebody to store it, and a stored liveness is the thing this module exists to
    prevent."""

    posting_id: int
    verdict: str
    signal: str
    detail: str = ""
    linkedin_guest: LinkedInGuestObservation | None = None
    #: A page that opens the job, set only when the probe learned the stored one does not.
    apply_url: str | None = None
    #: The ad's HTML out of the page that answered `alive`, when it carries one (T453). Read by
    #: `pipeline/live_text.py` in the run that asked, and never stored as a liveness.
    ad_html: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise UnknownLivenessVerdict(verdict=self.verdict)
        if self.signal not in SIGNALS:
            raise UnknownLivenessVerdict(signal=self.signal)
        expected = SIGNAL_VERDICTS[self.signal]
        if self.verdict != expected:
            raise ContradictoryLiveness(
                verdict=self.verdict, signal=self.signal, expected=expected
            )

    @property
    def withholds(self) -> bool:
        """Whether this result keeps the lead off the list. Exactly one verdict does."""
        return self.verdict == "dead"

    @property
    def gone_but_redirected(self) -> bool:
        """A gone-status that was forgiven because a redirect reached it.

        Exposed as a property so the runner counts it through the catalog rather than by
        comparing a signal string at the call site, and counted at all because otherwise this
        bucket disarms the gate silently: if an ATS starts fronting expired requisitions with
        `301 → 404`, every genuine gone posting reclassifies to `unknown`, `dead` goes to 0
        permanently, and the run reports "N checked, 0 gone, N unknown" — byte-identical to a run
        where every probe timed out. `0 dead` would read as the gate clause being MET while the
        detector was fully disarmed. A number that moves is the difference.
        """
        return self.signal == "refetch_gone_after_redirect"


def verdict_for_status(posting_id: int, status_code: int) -> Liveness:
    """Classify a completed page re-fetch. `GONE_STATUSES` is its only path to `dead`."""
    if status_code in GONE_STATUSES:
        return Liveness(
            posting_id=posting_id,
            verdict="dead",
            signal="refetch_gone",
            detail=f"HTTP {status_code}",
        )
    return Liveness(
        posting_id=posting_id,
        verdict="alive",
        signal="refetch_ok",
        detail=f"HTTP {status_code}",
    )


def verdict_for_failure(
    posting_id: int, status_code: int | None, detail: str, *, redirected: bool = False
) -> Liveness:
    """Classify a re-fetch that raised. A gone-status still counts — the Fetcher raises
    `FetchFailure` for every non-200, so a 404 arrives here rather than through
    `verdict_for_status`, and reading only the happy path would make the probe find nothing.

    `redirected` says whether the gone-status came from the URL that was asked about or from
    somewhere it was sent. Only the former withholds; see the module docstring. It is keyword-only
    and defaults to False so that a caller which cannot know defaults to the *stricter* reading of
    its own evidence rather than being handed a fail-open it never established.
    """
    if status_code is not None and status_code in GONE_STATUSES:
        # The caller's detail is kept, not replaced by a bare "HTTP 404": the `FetchFailure`
        # message carries the URL, and withholding a lead is the one outcome whose reason
        # somebody will want to check by hand.
        if redirected:
            return Liveness(
                posting_id=posting_id,
                verdict="unknown",
                signal="refetch_gone_after_redirect",
                detail=detail,
            )
        return Liveness(
            posting_id=posting_id, verdict="dead", signal="refetch_gone", detail=detail
        )
    return Liveness(
        posting_id=posting_id, verdict="unknown", signal="refetch_error", detail=detail
    )


def _cxs_error_code(body: bytes) -> object:
    """The `errorCode` of a CXS error body, or None if it is not one. Read as a field, never as a
    substring: a bot-blocker page that happens to contain `S22` must not read as a death."""
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return None
    return payload.get("errorCode") if isinstance(payload, dict) else None


def verdict_for_workday_cxs(
    posting_id: int, status_code: int, body: bytes, *, redirected: bool = False
) -> Liveness:
    """Classify an answer from a posting's Workday CXS endpoint (`providers/workday.cxs_job_url`).

    The posting PAGE answers 200 for a closed requisition, so its status means nothing; the
    endpoint's does. Measured 2026-10-25 against 23 known-closed and 9 known-open postings, all
    consistent: a live one answers 200 with a `jobPostingInfo` object, an unposted one 403 whose
    JSON `errorCode` is `S22`, a removed one 404. Only those three shapes earn a verdict. A 200
    without a live `jobPostingInfo` (`canApply: false` included) and any other status are
    `unknown`, and the redirect rule applies to both gone shapes exactly as it does to a page probe.
    """
    if status_code == 200:
        try:
            info = json.loads(body).get("jobPostingInfo")
        except (ValueError, RecursionError, AttributeError):
            info = None
        if isinstance(info, dict) and info.get("canApply") is not False:
            return verdict_for_status(posting_id, status_code)
        return Liveness(
            posting_id=posting_id,
            verdict="unknown",
            signal="refetch_error",
            detail="workday CXS 200 without a live jobPostingInfo",
        )
    if status_code == 403 and _cxs_error_code(body) == WORKDAY_UNPOSTED_CODE:
        if redirected:
            return Liveness(
                posting_id=posting_id,
                verdict="unknown",
                signal="refetch_gone_after_redirect",
                detail="workday CXS 403 S22 after a redirect",
            )
        return Liveness(
            posting_id=posting_id,
            verdict="dead",
            signal="workday_unposted",
            detail="workday CXS 403 S22",
        )
    return verdict_for_failure(
        posting_id, status_code, f"workday CXS HTTP {status_code}", redirected=redirected
    )


def verdict_for_oracle_details(
    posting_id: int, status_code: int, body: bytes, *, redirected: bool = False
) -> Liveness:
    """Classify an answer from a posting's Oracle HCM detail resource
    (`providers/oraclehcm.details_url_for_page`).

    The posting page is a client-rendered shell, so its 200 means nothing. The resource answers
    200 either way and its `items` carries the difference. Measured 2026-10-27 (D-648): of 40
    postings the scanner had proved closed, 33 answered an empty `items` and 7 still returned
    their requisition; of 40 their board had listed that morning, 38 returned it and 2 answered
    empty, both absent from their board's live search beside 3 of 3 alive controls. So an empty
    `items` is `dead`, a non-empty one `alive`, and anything else `unknown`. A requisition that
    is returned is `alive` even with a null `ExternalPostedStartDate`: one listed posting had it.
    """
    if status_code == 200:
        try:
            items = json.loads(body).get("items")
        except (ValueError, RecursionError, AttributeError):
            items = None
        if isinstance(items, list) and items:
            return verdict_for_status(posting_id, status_code)
        if isinstance(items, list):
            if redirected:
                return Liveness(
                    posting_id=posting_id,
                    verdict="unknown",
                    signal="refetch_gone_after_redirect",
                    detail="oracle details empty items after a redirect",
                )
            return Liveness(
                posting_id=posting_id,
                verdict="dead",
                signal="oracle_unposted",
                detail="oracle details 200 with empty items",
            )
        return Liveness(
            posting_id=posting_id,
            verdict="unknown",
            signal="refetch_error",
            detail="oracle details 200 without an items list",
        )
    return verdict_for_failure(
        posting_id, status_code, f"oracle details HTTP {status_code}", redirected=redirected
    )


def verdict_for_linkedin_guest(
    posting_id: int, status_code: int, body: bytes, *, redirected: bool = False
) -> Liveness:
    """Classify an answer from a job's LinkedIn guest endpoint (`lanes/linkedin.guest_posting_url`).

    The top card of a 200, the part before the description, decides it: the closed class is `dead`
    (`linkedin_closed`), a title over an empty place for the Apply button is `dead` too
    (`linkedin_not_accepting`), any other title is `alive`, and no title is `unknown`. A death
    reached through a redirect is `unknown`, by the module's redirect rule.

    A 404 with an EMPTY body is `dead` (T467): LinkedIn's answer for a job it removed. Measured
    2026-12-22: all 15 such jobs read "the job posting has been removed" signed in, and 0 of 4 open
    controls did. A path LinkedIn does not serve answers 404 with its error page, so a 404 with a
    body is `unknown`: an endpoint that moved must not close every LinkedIn lead. Every other
    non-200 is `unknown`; a 429 or 999 is rate-limiting, which says nothing about the job.
    """
    if status_code == 404 and not body:
        return _dead_unless_redirected(
            posting_id, "refetch_gone", "linkedin guest HTTP 404, empty", redirected=redirected
        )
    if status_code != 200:
        return Liveness(
            posting_id=posting_id,
            verdict="unknown",
            signal="refetch_error",
            detail=f"linkedin guest HTTP {status_code}",
        )
    description = _LINKEDIN_DESCRIPTION.search(body)
    top_card = body[: description.start()] if description is not None else body
    if _LINKEDIN_CLOSED.search(top_card):
        if redirected:
            return Liveness(
                posting_id=posting_id,
                verdict="unknown",
                signal="refetch_gone_after_redirect",
                detail="linkedin guest closed after a redirect",
            )
        return Liveness(
            posting_id=posting_id,
            verdict="dead",
            signal="linkedin_closed",
            detail="linkedin guest top card closed",
        )
    if _LINKEDIN_TOP_CARD_TITLE in top_card:
        if _LINKEDIN_NO_APPLY.search(top_card):
            if redirected:
                return Liveness(
                    posting_id=posting_id,
                    verdict="unknown",
                    signal="refetch_gone_after_redirect",
                    detail="linkedin guest without a way to apply, after a redirect",
                )
            return Liveness(
                posting_id=posting_id,
                verdict="dead",
                signal="linkedin_not_accepting",
                detail="linkedin guest top card has no way to apply",
            )
        return verdict_for_status(posting_id, status_code)
    return Liveness(
        posting_id=posting_id,
        verdict="unknown",
        signal="refetch_error",
        detail="linkedin guest 200 without a top card",
    )


def _unknown(posting_id: int, detail: str) -> Liveness:
    return Liveness(posting_id=posting_id, verdict="unknown", signal="refetch_error", detail=detail)


def _dead_unless_redirected(
    posting_id: int, signal: str, detail: str, *, redirected: bool
) -> Liveness:
    """A death read from a resource other than the one asked is `unknown` (the redirect rule)."""
    if redirected:
        return Liveness(
            posting_id=posting_id,
            verdict="unknown",
            signal="refetch_gone_after_redirect",
            detail=f"{detail} after a redirect",
        )
    return Liveness(posting_id=posting_id, verdict="dead", signal=signal, detail=detail)


def _json_object(body: bytes) -> dict[str, object] | None:
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def verdict_for_smartrecruiters_posting(
    posting_id: int,
    status_code: int,
    body: bytes,
    *,
    posting_ref: str,
    redirected: bool = False,
) -> Liveness:
    """Classify an answer from SmartRecruiters' posting API
    (`providers/smartrecruiters.posting_api_target`).

    Only one shape earns a verdict: a 200 whose object is the record of `posting_ref` (its `id`)
    and whose `active` is the JSON `false`. Measured 2026-11-09 (D-684) on four tenants plus
    Syncreon and Skyward: all 7 closed controls that read `active: false` were closed, and 0 of 8
    open controls did. Four more scanner-closed ids still answered `active: true` with a live
    page, so `active: true` is NOT `alive` here: it would clear earned strikes on the death-probe
    path for a posting the scanner had already seen leave its board. Every other answer, a wall
    included, is `unknown`, and the caller then asks the page as before.
    """
    if status_code != 200:
        return _unknown(posting_id, f"smartrecruiters posting API HTTP {status_code}")
    record = _json_object(body)
    if record is None or str(record.get("id")) != posting_ref:
        return _unknown(posting_id, "smartrecruiters posting API 200 without this posting's record")
    if record.get("active") is False:
        return _dead_unless_redirected(
            posting_id,
            "smartrecruiters_inactive",
            "smartrecruiters posting API active false",
            redirected=redirected,
        )
    return _unknown(posting_id, "smartrecruiters posting API 200 without active false")


def verdict_for_ashby_job(
    posting_id: int, body: bytes, *, job_id: str, embed_url: str
) -> Liveness:
    """Classify a 200 from Ashby's embedded job page (`providers/ashby.embedded_job_url`).

    Only a body that holds this job is `alive`. `customJobsPageUrl` is set when the employer uses
    its own careers site, where the hosted page a posting links to answers 404: the embed is then
    the page that opens the job."""
    if f'"posting":{{"id":"{job_id}"'.encode() not in body:
        return _unknown(posting_id, "ashby job page HTTP 200 without this job")
    return Liveness(
        posting_id=posting_id,
        verdict="alive",
        signal="refetch_ok",
        detail="HTTP 200",
        apply_url=embed_url if b'"customJobsPageUrl":"' in body else None,
    )


def verdict_for_greenhouse_job(
    posting_id: int,
    status_code: int,
    body: bytes,
    *,
    job_id: str,
    redirected: bool = False,
) -> Liveness:
    """Classify an answer from Greenhouse's public job resource
    (`providers/greenhouse.job_api_target`).

    The hosted page cannot say it: a closed job is redirected to its board with a 200, which read
    as `alive`. The resource answers a posted job with its record and any other id with
    `GREENHOUSE_NOT_FOUND`. Everything else is `unknown`."""
    record = _json_object(body)
    if status_code == 200 and record is not None and str(record.get("id")) == job_id:
        return verdict_for_status(posting_id, status_code)
    if status_code == 404 and record == GREENHOUSE_NOT_FOUND:
        return _dead_unless_redirected(
            posting_id,
            "greenhouse_unposted",
            "greenhouse job resource 404 Job not found",
            redirected=redirected,
        )
    return _unknown(posting_id, f"greenhouse job resource HTTP {status_code} without this job")


def verdict_for_eightfold_position(
    posting_id: int,
    status_code: int,
    body: bytes,
    *,
    position_id: str,
    redirected: bool = False,
) -> Liveness:
    """Classify an answer from an Eightfold tenant's `position_details`
    (`providers/eightfold.position_details_url`).

    The career page answers 200 for a closed position, so it says nothing. The API answers 200
    with `data.id` equal to the position asked about, or 404 with the application's own
    `Position not found` body. Measured 2026-11-09 (D-684) on six tenants: 10 of 10 scanner-closed
    positions answered that 404 and 9 of 9 listed ones answered their own record; one more
    position the store still listed as open answered 404 ~9 h after its scan and was gone from
    the live search that finds a live control. Anything else, a bare or CDN 404 included, is
    `unknown`: the provider documents that a detail 404 is not a close signal on its own.
    """
    record = _json_object(body)
    if status_code == 404:
        error = record.get("error") if record is not None else None
        if (
            record is not None
            and record.get("status") == 404
            and isinstance(error, dict)
            and error.get("message") == EIGHTFOLD_NOT_FOUND_MESSAGE
        ):
            return _dead_unless_redirected(
                posting_id,
                "eightfold_unposted",
                "eightfold position_details 404 Position not found",
                redirected=redirected,
            )
        return _unknown(posting_id, "eightfold position_details 404 without the application body")
    if status_code == 200 and record is not None:
        data = record.get("data")
        if isinstance(data, dict) and str(data.get("id")) == position_id:
            return verdict_for_status(posting_id, status_code)
    return _unknown(
        posting_id, f"eightfold position_details HTTP {status_code} without this position"
    )


def verdict_for_eightfold_legacy_job(
    posting_id: int,
    status_code: int,
    body: bytes,
    *,
    position_id: str,
    redirected: bool = False,
) -> Liveness:
    """Classify an answer from a legacy SmartApply tenant's `/api/apply/v2/jobs/{id}` (D-706, T346).

    This resource says nothing, either way. Measured 2026-11-25 on three tenants, 9 of 9 listed
    positions answered 200 with their own `id`, and an id never listed answered 404
    `{"message": "Job with ID {id} not found"}`. Measured again 2026-12-14 (T346), through
    boardwatch's own Fetcher on three legacy tenants (Netflix, Liberty Mutual, New York Life):
    17 of 17 postings the scanner had closed (listing absence, `consecutive_missing >= 2`, some
    closed 2026-11-28) still answered 200 with their own full record, exactly like 15 of 15 open
    ones. Closed ids never answer the 404 either, so there is no promotion to earn: the owed
    known-closed-controls promotion of that 404 (D-684, two tenants) is dropped, and every answer
    here is `unknown` under its own detail — the same reading SmartRecruiters' `active: true`
    gets (D-684), because a 200 here is NOT `alive` and must not clear earned strikes.
    """
    record = _json_object(body)
    if status_code == 200 and record is not None and str(record.get("id")) == position_id:
        return _unknown(
            posting_id,
            "eightfold legacy job 200 is not evidence of an open job (closed jobs answer it too)",
        )
    if status_code == 404 and record == {"message": f"Job with ID {position_id} not found"}:
        # Not `dead`: closed ids never answer this (T346), so it is no death signal.
        return _unknown(
            posting_id, "eightfold legacy job 404 not found; no known-closed control yet"
        )
    return _unknown(posting_id, f"eightfold legacy job HTTP {status_code} without this position")


def verdict_for_adp_requisition(
    posting_id: int, status_code: int, body: bytes, *, redirected: bool = False
) -> Liveness:
    """Classify an answer from ADP WorkforceNow's public requisition resource
    (`providers/adp.requisition_url_for_page`).

    The recruitment page is one JavaScript shell for every jobId: 12 captures from two tenants,
    six open and six closed, were byte-identical. The resource is not: measured 2026-11-09
    (D-684), 6 of 6 jobIds in a tenant's complete listing returned their requisition and 6 of 6
    absent from it returned the empty object in `ADP_EMPTY_REQUISITION_KEYS`. A requisition that
    is returned is `alive`; exactly the empty object is `dead`; every other answer is `unknown`.
    """
    if status_code != 200:
        return _unknown(posting_id, f"adp requisition HTTP {status_code}")
    record = _json_object(body)
    if record is None:
        return _unknown(posting_id, "adp requisition 200 that is not a JSON object")
    item_id = record.get("itemID")
    if isinstance(item_id, str) and item_id and record.get("requisitionTitle"):
        return verdict_for_status(posting_id, status_code)
    if set(record) == ADP_EMPTY_REQUISITION_KEYS and all(v == [] for v in record.values()):
        return _dead_unless_redirected(
            posting_id, "adp_unposted", "adp requisition 200 empty", redirected=redirected
        )
    return _unknown(posting_id, "adp requisition 200 that is neither posted nor empty")


def apple_route_not_found(errors: object) -> bool:
    """Whether a hydration blob's `errors` is the site's own 404 for the job and nothing else.

    Measured 2026-12-10: 9 of 9 closed jobs carried exactly this error with a root-only
    `loaderData`, and none of 117 pages with a job carried any. Every other recorded error is a
    route that failed to load: an outage, not a closed job."""
    if not isinstance(errors, dict) or set(errors) != {"jobDetails"}:
        return False
    error = errors["jobDetails"]
    return (
        isinstance(error, dict)
        and error.get("status") == 404
        and error.get("__type") == "RouteErrorResponse"
    )


def verdict_for_apple_detail(
    posting_id: int, status_code: int, loader: dict[str, object] | None, *, redirected: bool
) -> Liveness:
    """Classify a 200 from a `jobs.apple.com` detail page by its hydration blob's `loaderData`
    (T382, D-753). The page answers 200 open or closed (`providers/apple.py`, property 7), but its
    data differs: measured 2026-12-09, 6 of 6 postings the Apple board still listed carried
    `jobDetails`, and 5 of 5 it had closed carried `loaderData` with only `root`, as an id the site
    never had does. `jobDetails` is `alive`; exactly `root` is `dead` unless the request ended on
    another position; any other shape, or a page whose blob did not parse (`loader` None: a wall),
    is `unknown`, because that 200 is no evidence and must not clear earned strikes."""
    if status_code != 200:
        return verdict_for_status(posting_id, status_code)
    if loader is None:
        return _unknown(posting_id, "apple detail 200 without a readable hydration blob")
    if isinstance(loader.get("jobDetails"), dict):
        return verdict_for_status(posting_id, status_code)
    if set(loader) == {"root"}:
        return _dead_unless_redirected(
            posting_id, "apple_unposted", "apple detail 200 without jobDetails",
            redirected=redirected,
        )
    return _unknown(posting_id, "apple detail 200 with neither jobDetails nor only root")


def verdict_for_marked_page(
    posting_id: int, status_code: int, body: bytes, asked_url: str, final_url: str, *, host: str
) -> Liveness:
    """Classify a 200 page fetch on a `PAGE_CLOSED_MARKERS` host (D-751). `dead` when the page
    asked about is marked closed and carries no open markup, or when the site sent the request to
    its own not-found page (that redirect IS the answer, so the redirect rule does not apply to it).
    `unknown` when the host's bot check answered instead (T571): read as `alive` it clears a strike.
    Every other answer is the plain page's reading: a 200 is `alive`, exactly as before."""
    markers = PAGE_CLOSED_MARKERS[host]
    final, asked = urlsplit(final_url), urlsplit(asked_url)
    if status_code == 200 and (final.hostname or "").lower() == host:
        key, value = markers.not_found_query or ("", "")
        if final.path == markers.not_found_path or (
            key and final.path in ("", "/") and parse_qs(final.query).get(key) == [value]
        ):
            return Liveness(
                posting_id=posting_id,
                verdict="dead",
                signal="page_marked_closed",
                detail=f"redirected to the not-found page {final_url}",
            )
        if markers.challenge_markup is not None and markers.challenge_markup in body:
            return Liveness(
                posting_id=posting_id,
                verdict="unknown",
                signal="refetch_error",
                detail=f"{host} answered with its bot check",
            )
        if markers.closed_markup in body and markers.open_markup not in body:
            return _dead_unless_redirected(
                posting_id,
                "page_marked_closed",
                f"{host} page marked closed",
                redirected=(final.path, unquote(final.query))
                != (asked.path, unquote(asked.query)),
            )
    return verdict_for_status(posting_id, status_code)


_JOB = r"(?:job|position|posting|role|requisition|opening|vacancy|opportunity|listing)"
_THIS_JOB_IS = (
    rf"(?:this|the|that)\s+(?:\w+\s+){{0,2}}{_JOB}(?:\s+(?:you|that|which)\b[^.!?\n]{{1,50}}?)?"
    r"\s+(?:is|was|has)\s+(?:now\s+|currently\s+|already\s+)?(?:been\s+)?"
)
_BY_NOW = r"(?:\s+(?:any\s?more|at\s+(?:this|the)\s+(?:time|moment)))?"
# A line's end is no end when the next one goes on in lower case ("applications / from agencies").
_ENDS = r"\s*(?:$(?!\s*(?-i:[a-z]))|[.!;:\u2026\u2013\u2014]|-(?!\w))"
# A line that OPENS with the statement, and a statement that ENDS there. "We accept applications
# until the position is filled" is an open ad's sentence, and so is "This position is not open to
# candidates requiring sponsorship". A closed job may go on ("has been filled, but"), and what is
# only "not available" or "accepting applications" may not: "or resumes from agencies" follows.
_SAYS_CLOSED = re.compile(
    rf"""(?imx)^\W*
    (?:thank\s+you\s+for\s+your\s+interest\s+in\s+a\s+position\s+with\s+[^.!?\n]{{1,60}}[.!]\s+)?
    (?:(?:we\s+are|we.re)?\s*(?:sorry|unfortunately)\b[\s,.!:;\u2026-]*(?:but\s+)?)?
    (?:
      {_THIS_JOB_IS}
      (?:no\s+longer\s+(?:available|open|active|posted)
         |unavailable|filled|closed|expired|removed|inactive){_BY_NOW}\b
      (?={_ENDS}|\s*(?:,|(?:and|or|please)\b))
    | (?:{_THIS_JOB_IS}(?:no\s+longer\s+accepting(?:\s+applications)?
         |not\s+(?:currently\s+)?(?:available|open|accepting(?:\s+applications)?))
       |(?:we\s+are\s+|we.re\s+)?no\s+longer\s+accepting\s+applications){_BY_NOW}\b
      (?={_ENDS})
    | (?:thank\s+you\s+for\s+your\s+interest[.!]\s+)?we\s+are\s+currently\s+not\s+accepting
      \s+any\s+further\s+applicants\s+for\s+this\s+role(?={_ENDS})
    )"""
)
# UKG (`*.ultipro.com`, `*.ukg.net`) writes its closed sentence with a script, so the page's text
# never says it. Measured 2026-12-25 on 13 leads: the 3 closed ones carried this element and no job
# data, the 10 open ones the job data and not this element.
_UKG_CLOSED = b'data-i18n="Opportunity.OpportunityError.OpportunityUnavailableMessage"'
_UKG_OPEN = b"CandidateOpportunityDetail({"
# A job closed by its employer keeps its data, with this flag (T554). Measured 2026-12-26 on 12
# leads: `true` on the 4 whose page says "Closed" and a date, `false` on the 8 open ones.
_UKG_CLOSED_FLAG = re.compile(rb'"OpportunityIsClosed"\s*:\s*true\b')
# Google's jobs site (T553), measured 2026-12-26: 10 closed jobs and one made-up id carried this
# heading, 7 open jobs did not.
_GOOGLE_CLOSED = b">Job not found.</h2>"
_NOT_FOUND_PATH = re.compile(
    r"(?i)(?:^|[/_-])(?:job|page|posting|position)?[-_]?not[-_]?(?:found|available)(?:$|[/._-])"
    r"|/404(?:$|[/.])"
)
_NOT_FOUND_QUERY = re.compile(
    r"(?i)(?:^|&)(?:error=true|errortype=404|\w+=job_not_found|jobnotfound=true)(?:&|$)"
)
# PeopleSoft sends a job the site does not post from its job page to its search page (T553): 5 of 6
# sites did so with a made-up id, and 8 of 8 open jobs stayed on the job page.
_PEOPLESOFT_JOB = "HRS_APP_JBPST_FL"
_PEOPLESOFT_SEARCH = "HRS_APP_SCHJOB_FL"
# Where these hosts send a job that is gone, when no general rule can say so (T553). A list beside
# the job's address is no evidence elsewhere: in an outage Garmin and Constellation send open jobs
# to one. VIVA's front page also carries `JobPosting` data that names no job of its own. ACA's error
# page is its answer to a made-up id too; on other hosts it may be a server's fault. Coalition's
# (testedrecruits) and Link's (hireclick) lists, T555, measured 2026-12-26: 4 open jobs of each
# stayed on their own page; Link sends a made-up id there too, Coalition answers one 404.
_GONE_PAGES = {
    "app.testedrecruits.com": "/jobsListings/1/coalition-technologies",
    "careers.acaglobal.com": "/errorpage",
    "careers.viva-it.com": "",
    "corporate.target.com": "/careers",
    "linkmfg.hireclick.com": "/jobboard",
}
# Data with an empty title is the template of a job page without its job (CGI, on njoyn.com).
_JOB_DATA = re.compile(
    rb"""["']JobPosting["'](?!\s*,\s*"title"\s*:\s*"")|schema\.org/JobPosting"""
)
# On a Phenom page the closed sentence is in the template of every job, open ones included.
_PHENOM = b"phApp"
_ID_TOKEN = re.compile(r"[0-9a-f]{8}-[0-9a-f-]{27}|\d+")
_NOT_ALNUM = re.compile(r"[\W_]+")
# The last part of an address that lists jobs. None at all, or a language, is a front page.
_LIST_PAGE = re.compile(
    r"(?:[a-z]{2}(?:[-_][a-z]{2})?|(?:[a-z_-]*[_-])?(?:jobs?|careers?|postings?|openings?"
    r"|positions?|opportunities|vacancies|employment|search))?"
)


def _bare(host: str | None) -> str:
    return (host or "").lower().removeprefix("www.")


def _numbers(text: str) -> set[str]:
    return {token.lstrip("0") for token in _ID_TOKEN.findall(text)}


def _sent_up(asked_url: str, final_url: str) -> bool:
    """Whether the site answered a job's address with the list above it: `/jobs/123` with `/jobs`.
    Only an address known to be a list counts, because `/jobs/123/engineer` is shortened to the
    job's own `/jobs/123`; and not when what the address adds names a job: a long number, the job's
    own number (`/jobs?id=0123`) or its own words (`/careers?job=Software+Engineer`)."""
    asked, final = urlsplit(asked_url.lower()), urlsplit(final_url.lower())
    was, now = asked.path.rstrip("/"), final.path.rstrip("/")
    if _bare(asked.hostname) != _bare(final.hostname) or not was.startswith(now + "/"):
        return False
    if not _LIST_PAGE.fullmatch(now.rpartition("/")[2]):
        return False
    added = unquote(f"{final.query}#{final.fragment}")
    numbers = _numbers(added)
    if any(len(number) > 3 for number in numbers) or numbers & _numbers(
        f"{asked.path}?{asked.query}"
    ):
        return False
    dropped = (_NOT_ALNUM.sub("", unquote(part)) for part in was[len(now) :].split("/"))
    return not any(part and part in _NOT_ALNUM.sub("", added) for part in dropped)


def _sent_to_gone_page(asked_url: str, final_url: str) -> bool:
    """Whether the site answered a job's address with the page it shows for a job it no longer has:
    a `_GONE_PAGES` host's own, or PeopleSoft's search page in place of its job page."""
    asked, final = urlsplit(asked_url), urlsplit(final_url)
    host = _bare(final.hostname)
    if _bare(asked.hostname) != host:
        return False
    was, now = asked.path.rstrip("/"), final.path.rstrip("/")
    if was != now:
        return _GONE_PAGES.get(host) == now
    return parse_qs(asked.query).get("Page") == [_PEOPLESOFT_JOB] and (
        parse_qs(final.query).get("Page") == [_PEOPLESOFT_SEARCH]
    )


def verdict_for_job_page(
    posting_id: int, body: bytes, asked_url: str, final_url: str
) -> Liveness:
    """Classify a 200 from an ordinary careers page by what the page itself answers (D-800). `dead`
    needs one of three statements and no `JobPosting` data, or the site's own page for a job that is
    gone, whatever data that page carries (T553); anything else keeps the plain page's reading,
    `alive`, because a page this cannot read is no evidence against the job."""
    alive = verdict_for_status(posting_id, 200)

    def dead(signal: str, detail: str) -> Liveness:
        return Liveness(posting_id=posting_id, verdict="dead", signal=signal, detail=detail)

    if _sent_to_gone_page(asked_url, final_url):
        return dead("page_sent_to_list", f"sent to {final_url}")
    if _JOB_DATA.search(body):
        return alive

    if final_url and final_url != asked_url:
        asked, final = urlsplit(asked_url), urlsplit(final_url)
        # Not when the job's own address reads so: one job's number is 404 (`/careers/404`).
        lost = _NOT_FOUND_PATH.search(final.path) and not _NOT_FOUND_PATH.search(asked.path)
        if lost or _NOT_FOUND_QUERY.search(final.query):
            return dead("page_not_found_url", f"sent to {final_url}")
        if _sent_up(asked_url, final_url):
            return dead("page_sent_to_list", f"sent to {final_url}")
    if _UKG_CLOSED in body and _UKG_OPEN not in body:
        return dead("page_says_closed", "UKG page without its opportunity")
    if _UKG_CLOSED_FLAG.search(body):
        return dead("page_says_closed", "UKG page marks its opportunity closed")
    if _GOOGLE_CLOSED in body and _bare(urlsplit(final_url or asked_url).hostname) == "google.com":
        return dead("page_says_closed", "Job not found")
    if _PHENOM not in body:
        said = _SAYS_CLOSED.search(html_to_text(body.decode("utf-8", "replace")))
        if said is not None:
            return dead("page_says_closed", " ".join(said.group(0).split()))
    return alive


def verdict_for_moved_page(verdict: Liveness) -> Liveness:
    """A careers page's gone-status that a redirect reached counts as the job's own (D-800): the
    link the user would follow ends there. All 15 measured were dead in a browser. Only for a page:
    a provider's API answered from elsewhere is still no evidence (`refetch_gone_after_redirect`),
    and two strikes in different runs still close nothing on one answer."""
    if not verdict.gone_but_redirected:
        return verdict
    return replace(verdict, verdict="dead", signal="page_gone_after_redirect")


def verdict_for_indeed_status(posting_id: int, expired: bool | None) -> Liveness:
    """Classify Indeed's own answer about one of its ads. None is an ad the answer leaves out while
    it answers for others: Indeed has dropped it (22 of 50 ads seen closed, 0 of 50 seen open)."""
    if expired is False:
        return Liveness(posting_id, "alive", "refetch_ok", "Indeed: open")
    return Liveness(
        posting_id, "dead", "indeed_expired", "Indeed: expired" if expired else "Indeed: ad gone"
    )


def verdict_for_board_status(posting_id: int, status: str, host: str, posting_ref: str) -> Liveness:
    """Classify a watched board's stored row for a posting named by its own URL (T382).

    `closed` is `dead` (`board_closed`): the board that owns the job closed it, and the page
    itself answers the same 200 shell for a closed job, an unknown id and a live one
    (`jobs.northropgrumman.com`), so the page can never say this. `open` is `unknown`, not
    `alive`: the board lists without refreshing (its listing is not a fresh sighting), so an
    open row is no evidence the job is still live and must not clear earned strikes — the
    same reading `verdict_for_smartrecruiters_posting` gives `active: true`. Any other stored
    value is `unknown` too: the catalog is closed, and a value outside it says nothing."""
    if status == "closed":
        return Liveness(
            posting_id=posting_id,
            verdict="dead",
            signal="board_closed",
            detail=f"{host} board posting {posting_ref} closed",
        )
    return _unknown(posting_id, f"{host} board posting {posting_ref} {status}")


def verdict_without_url(posting_id: int) -> Liveness:
    """`postings.url` is nullable. Nothing to ask, so nothing is claimed."""
    return Liveness(posting_id=posting_id, verdict="unknown", signal="no_url")


__all__ = [
    "GONE_STATUSES",
    "LINKEDIN_CLOSED_CLASS",
    "PAGE_CLOSED_MARKERS",
    "SIGNALS",
    "SIGNAL_VERDICTS",
    "VERDICTS",
    "WORKDAY_UNPOSTED_CODE",
    "ContradictoryLiveness",
    "Liveness",
    "UnknownLivenessVerdict",
    "verdict_for_failure",
    "verdict_for_indeed_status",
    "verdict_for_job_page",
    "verdict_for_linkedin_guest",
    "verdict_for_moved_page",
    "verdict_for_status",
    "verdict_for_workday_cxs",
    "verdict_without_url",
]
