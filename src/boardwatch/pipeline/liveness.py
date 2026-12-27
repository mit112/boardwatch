"""Re-fetch the shortlist's postings and drop the ones that are provably gone (P6 item 6).

Sits between the ranker and the tailor loop, which is the only place it can sit: the gate clause
is "**0** dead postings reaching the lead list", and the lead list is what the tailor loop
builds. Ranking is a pure DB read by design and stays that way — `rank_open_postings` does no
network I/O and this does not change that.

Scale is what makes it affordable. The ranker's corpus is ~23,000 open postings; its shortlist
is `--top N`, defaulting to 10 (`DEFAULT_TOP_N`; 8 -> 40 by D-272, 40 -> 10 by D-293).
Probing the shortlist is tens of requests; probing the corpus would be a second full crawl
and is never done.

The prober is passed IN rather than constructed here, and `None` means "not probed". That is the
fail-open direction spelled as a default: a caller that says nothing gets today's behaviour and
a funnel that reports the check as *unmeasured* rather than as zero dead (the D-022/D-023 rule).
`cli/run_cmd.py` supplies the real one, so a real run always checks.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from queue import SimpleQueue
from threading import Event
from time import monotonic
from urllib.parse import unquote, urlsplit

from rich.console import Console
from sqlalchemy import Engine, func, select

from boardwatch.core.html_text import unescape_html_field
from boardwatch.core.liveness import (
    GONE_STATUSES,
    PAGE_CLOSED_MARKERS,
    LinkedInGuestObservation,
    Liveness,
    apple_route_not_found,
    verdict_for_adp_requisition,
    verdict_for_apple_detail,
    verdict_for_ashby_job,
    verdict_for_board_status,
    verdict_for_eightfold_legacy_job,
    verdict_for_eightfold_position,
    verdict_for_failure,
    verdict_for_greenhouse_job,
    verdict_for_indeed_status,
    verdict_for_job_page,
    verdict_for_linkedin_guest,
    verdict_for_marked_page,
    verdict_for_moved_page,
    verdict_for_oracle_details,
    verdict_for_smartrecruiters_posting,
    verdict_for_status,
    verdict_for_workday_cxs,
    verdict_without_url,
)
from boardwatch.core.politeness import Fetcher, FetchFailure, FetchResult
from boardwatch.core.settings import Settings
from boardwatch.lanes.dereference import unwrapped_redirect
from boardwatch.lanes.indeed import (
    AD_PAGE_HOSTS,
    STATUS_KEYS_PER_REQUEST,
    ad_key,
    parse_status,
    search_url,
    status_body,
)
from boardwatch.lanes.indeed import API_HEADERS as INDEED_HEADERS
from boardwatch.lanes.indeed import LANE_NAME as INDEED_LANE
from boardwatch.lanes.jsonld import body_html, job_postings
from boardwatch.lanes.linkedin import LANE_NAME as LINKEDIN_LANE
from boardwatch.lanes.linkedin import description_html, guest_posting_url
from boardwatch.pipeline.progress import StageProgress
from boardwatch.providers.adp import requisition_url_for_page
from boardwatch.providers.apple import detail_position_id, hydration_data
from boardwatch.providers.ashby import embedded_ad_html, embedded_job_url
from boardwatch.providers.eightfold import ad_html as eightfold_ad_html
from boardwatch.providers.eightfold import (
    board_api,
    position_page_target,
)
from boardwatch.providers.greenhouse import job_api_target, own_site_job_api_target
from boardwatch.providers.oraclehcm import FRONT_END_HOSTS, details_url_for_page
from boardwatch.providers.oraclehcm import ad_html as oracle_ad_html
from boardwatch.providers.smartrecruiters import posting_api_target
from boardwatch.providers.workday import cxs_job_url
from boardwatch.store.application_destinations import verified_application_url
from boardwatch.store.tables import board_scans, companies, postings

# T282: a Recruitics tracking redirect sends the browser to the employer page in its `rx_url`
# (same host and path, measured 2026-12-01). A page probe follows it, so its 404 is
# `refetch_gone_after_redirect` and can never strike; a Workday or Oracle HCM page inside one is
# asked through its API like any other, and a page on `_DIRECT_PAGE_HOSTS` is asked itself.
# Every other probe keeps the stored URL.
# T382 part (1): inner hosts whose own page answers 410 for a closed or unknown job and 200 for a
# live one (measured 2026-12-07), so the page is asked directly. Exact hosts, each measured: an
# inner host that answers a dead job 200 (Northrop Grumman) or refuses a plain client (Meta) keeps
# the wrapper probe; a page on a `PAGE_CLOSED_MARKERS` host (SAIC) is asked and read for its own
# closed marking (D-751), and a jobs.apple.com detail page for its `jobDetails` data (D-753).
# Only 410 strikes on `_DIRECT_PAGE_HOSTS`: a dead job was measured answering 410, never 404, so a
# 404 is not evidence either way and reads `unknown`.
# T382 part (2): `jobs.northropgrumman.com` answers the same 200 shell for a closed job, an unknown
# id and a live one (`position_page_target`'s shape below), so its page can never answer. It is a
# WATCHED Eightfold board that closes its own postings through its listing, and 222 open Indeed-lane
# rows wrap its `careers/job/<digits>` URLs whose digits are its `provider_posting_id` (116 of them
# at a board posting already CLOSED, measured 2026-12-14), so for that exact shape the STORE answers
# instead (`board_closed`): closed is `dead`, open is `unknown` (the listing is not a fresh
# sighting), and no such posting or board falls through to the page probe unchanged.
_DIRECT_PAGE_HOSTS = frozenset({"careers.rtx.com", "careers.chewy.com"})
_DIRECT_PAGE_GONE = frozenset({410})


# LinkedIn's guest endpoint answers about 5 requests a second apart, then 429 for 10 to 31 s. Asked
# once at the default pace, 29 of the 36 LinkedIn leads of nightly 3092's slate read `unknown` and
# were served. Of 45 leads that had read so, asked again, 36 were closed or removed (2026-12-22,
# T460). At this pace with this many tries 25 of 25 answered.
_LINKEDIN_GUEST_DELAY_SECONDS = 3.0
_LINKEDIN_GUEST_ATTEMPTS = 4
# After this many leads in a row were refused on every try, waiting is not working: each later one
# is asked once, until one answers. Without it a night LinkedIn refuses would wait on 200 leads.
_LINKEDIN_REFUSED_IN_A_ROW = 3


def _with_ad(
    verdict: Liveness, content: bytes, read: Callable[[bytes], str | None]
) -> Liveness:
    """`verdict` with the ad's HTML when the job is live and the answer carries one (T453). A page
    this cannot read costs the text and never the verdict."""
    if verdict.verdict != "alive":
        return verdict
    try:
        ad = read(content)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return verdict
    return replace(verdict, ad_html=ad) if ad else verdict


def _workday_ad(content: bytes) -> str:
    return str(json.loads(content)["jobPostingInfo"]["jobDescription"] or "")


def _greenhouse_ad(content: bytes) -> str:
    return unescape_html_field(
        str(json.loads(content)["content"] or ""), outer_encoded=True
    )


def _page_ad(content: bytes) -> str | None:
    """The page's own `JobPosting`, only when it has exactly one: a page listing several does not
    say which is the job asked about."""
    found = list(job_postings(content.decode("utf-8", "replace")))
    return body_html(found[0]) if len(found) == 1 else None


# A probe of one posting. Injectable so tests never touch the network and so the pipeline does
# not have to know how a URL is fetched.
LivenessProber = Callable[[int, str], Liveness]

# What a watched board's stored rows say about one of its postings, keyed by the board's HOST
# (an Eightfold slug is its host) and the board's own posting id: `open`, `closed`, or None when
# no such board or posting is stored. Read-only by contract — the seam exists so the prober
# answers from the store without opening a second engine per call.
BoardStatusLookup = Callable[[str, str], str | None]


def engine_board_status(engine: Engine) -> BoardStatusLookup:
    """The production board seal: indexed SELECTs per lookup, through the caller's engine.

    Exact `provider_posting_id` match under the `eightfold` company whose slug is the host
    (case-folded both sides, as hosts are) and which is WATCHED — the ticket's scope: only a
    board the scanner enumerates can have closed its own postings through its listing, so an
    unwatched company's stored status is no board answer. A `pst_...` id can never match digits
    and a posting stored under another board is never this board's answer. Never writes.

    The latest-scan guard (fix round 1): `closed` is answered ONLY when the board's most
    recent `board_scans` row with `scan_kind='board'` is `complete` with `detail_deferred = 0`
    (NULL counts as unknown, never as 0; no such row is unknown too). A posting that closed,
    later reappeared in the listing, and was then deferred by the detail budget
    (`providers/eightfold.py` past `detail_budget`) is never re-applied —
    `scan/apply.py::_reset_listed_but_unrefreshed` resets only OPEN rows — so it stays `closed`
    in the store while live, and must not answer `board_closed`. Every other latest-scan shape
    reads `unknown`, exactly as an open posting does. Measured on the live store: the Northrop
    board deferred 0 details on each of its last 12 scans, so the guard costs nothing there.
    """

    def lookup(host: str, posting_ref: str) -> str | None:
        with engine.connect() as conn:
            rows = conn.execute(
                select(postings.c.status, companies.c.id.label("company_id"))
                .select_from(postings.join(companies, companies.c.id == postings.c.company_id))
                .where(
                    companies.c.provider == "eightfold",
                    companies.c.watched.is_(True),
                    func.lower(companies.c.slug) == host.lower(),
                    postings.c.provider_posting_id == posting_ref,
                )
            ).all()
            # More than one matching board posting — two watched eightfold companies whose slugs
            # differ only by case (`UNIQUE(provider, slug)` is case-sensitive; such pairs are
            # documented in `store/queries.py`) — is `unknown`, fail open, never a pick: one of
            # them may say closed while the other says open, and guessing either way withholds
            # or serves on a coin flip. `.all()` + length, never `one_or_none()`, which would
            # raise `MultipleResultsFound` out of the prober and abort the run (fix round 2).
            if len(rows) != 1:
                return None if not rows else "unknown"
            row = rows[0]
            status, company_id = str(row.status), int(row.company_id)
            if status != "closed":
                return status
            latest = conn.execute(
                select(board_scans.c.status, board_scans.c.detail_deferred)
                .where(
                    board_scans.c.company_id == company_id,
                    board_scans.c.scan_kind == "board",
                )
                .order_by(board_scans.c.id.desc())
                .limit(1)
            ).one_or_none()
        if latest is None or latest.status != "complete" or latest.detail_deferred != 0:
            return "unknown"
        return status

    return lookup


def asked_url(url: str | None, destination: str | None) -> str:
    """The one page that says whether a lead is live: the employer's recorded destination, or the
    posting's own URL when there is none. Empty when the posting has neither.

    Never both. A LinkedIn or Indeed copy is often closed while the employer still takes
    applications (measured 2026-12-10: the employer's page was live for 7 of the 27 leads LinkedIn
    called closed), so a closed copy is no evidence about a job whose employer page is known, not
    even when that page cannot be read."""
    return destination or url or ""


# What Indeed says about ads by key: whether each is expired, None when it does not say. A key the
# answer leaves out is an ad Indeed has dropped. Raises when nothing could be asked.
IndeedStatusProber = Callable[[Sequence[str]], Mapping[str, bool | None]]

# How many of a night's Indeed requests the shortlist may use. With the sweep's 13 that is the 15
# the owner approved; the leads past it are asked as pages, as before.
INDEED_SHORTLIST_REQUESTS = 2


def build_indeed_prober(settings: Settings) -> IndeedStatusProber | None:
    """Ask Indeed's own API which of its ads are still open, 100 at a time (D-800). None unless the
    user enabled the Indeed lane: it is the lane's opt-in endpoint. The page itself refuses this
    client more often than not, so before this nothing could say that an Indeed job had closed."""
    if INDEED_LANE not in settings.lanes_enabled:
        return None
    fetcher = Fetcher(settings.model_copy(update={"retry_attempts": 1}))

    def ask(keys: Sequence[str]) -> Mapping[str, bool | None]:
        # `www.indeed.com` is the US site, whatever countries the lane searches.
        url = search_url("USA")
        return parse_status(
            fetcher.post_json(url, status_body(keys), headers=INDEED_HEADERS).content
        )

    return ask


def indeed_answers(
    ads: Sequence[tuple[int, str]], prober: IndeedStatusProber
) -> dict[int, Liveness]:
    """What one request says about up to 100 `(posting id, ad page)`. Silence about one ad is Indeed
    having dropped it; silence about all of them, like any fault, is `unknown`."""
    keys = {posting_id: ad_key(url) for posting_id, url in ads}
    try:
        answer = prober(sorted({key for key in keys.values() if key is not None}))
        fault = "" if answer else "Indeed named none of the ads asked about"
    except Exception as exc:  # noqa: BLE001 - a fault is `unknown`, never `dead`
        answer, fault = {}, f"{type(exc).__name__}: {exc}"

    def verdict(posting_id: int, key: str | None) -> Liveness:
        if fault or key is None:
            return verdict_for_failure(posting_id, None, fault or "no ad key in the address")
        if key in answer and answer[key] is None:
            return verdict_for_failure(posting_id, None, "Indeed named the ad and gave no status")
        return verdict_for_indeed_status(posting_id, answer.get(key))

    return {posting_id: verdict(posting_id, key) for posting_id, key in keys.items()}


def _is_ad(url: str) -> bool:
    return _host(url) in AD_PAGE_HOSTS and ad_key(url) is not None


def _host(url: str) -> str:
    """The page's host. A stored URL that does not parse is asked like any other: the prober
    answers it `unknown`."""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def ask_side_by_side(
    questions: Sequence[tuple[int, str]], prober: LivenessProber, *, workers: int
) -> Iterator[tuple[int, str, Liveness, float]]:
    """Ask about every `(posting id, URL)`, hosts side by side and one host's pages in the order
    given, and yield each `(posting id, URL, answer, seconds)` as it lands.

    Nearly all of a probe is waiting: one page at a time, 600 pages took 23 minutes (run 3098).
    The `Fetcher` still paces each host alone, so no site sees more than it did. Answers are yielded
    on the caller's thread, so the store keeps one writer. A prober that raises ends the pass as it
    did before: every answer already yielded stands. `workers` 1 keeps the order given.
    """
    if workers <= 1:
        for posting_id, url in questions:
            started = monotonic()
            yield posting_id, url, prober(posting_id, url), monotonic() - started
        return
    hosts: dict[str, list[tuple[int, str]]] = {}
    for posting_id, url in questions:
        hosts.setdefault(_host(url), []).append((posting_id, url))
    answers: SimpleQueue[tuple[int, str, Liveness, float] | BaseException] = SimpleQueue()
    stop = Event()

    def ask_host(pages: Sequence[tuple[int, str]]) -> None:
        for posting_id, url in pages:
            if stop.is_set():
                return
            started = monotonic()
            try:
                answer = prober(posting_id, url)
            except BaseException as exc:  # noqa: BLE001 - raised again on the caller's thread
                answers.put(exc)
                return
            answers.put((posting_id, url, answer, monotonic() - started))

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="liveness") as pool:
        # The longest queue first: LinkedIn's alone sets how long the pass takes.
        for pages in sorted(hosts.values(), key=len, reverse=True):
            pool.submit(ask_host, pages)
        try:
            for _ in questions:
                landed = answers.get()
                if isinstance(landed, BaseException):
                    raise landed
                yield landed
        finally:
            stop.set()


def asks_linkedin_guest(settings: Settings) -> bool:
    """Whether the prober asks a LinkedIn job-view URL through the guest endpoint (D-653).

    Only when the user enabled the LinkedIn lane: that endpoint is the lane's opt-in request
    (D-290). One function, so the death probe's ordering and the prober cannot disagree on it.
    """
    return LINKEDIN_LANE in settings.lanes_enabled


def build_prober(
    settings: Settings, *, board_status: BoardStatusLookup | None = None
) -> LivenessProber:
    """The production prober: one GET per posting through the politeness Fetcher.

    `retry_attempts=1`. Retrying is right for a scan, which must not lose a whole board to one
    blip, and wrong here: a liveness probe is a point-in-time question whose unknown answer is
    already safe, so a retry buys nothing and spends the operator's morning. With the Fetcher's
    30 s read timeout, one attempt bounds a shortlist of 20 at ten minutes in the pathological case
    instead of thirty. LinkedIn's guest endpoint is the exception: its 429 is its ordinary answer to
    a sixth quick request and clears in seconds, so it is asked slower and again (T460).

    GET, not HEAD: `Fetcher` exposes `get`/`post_json` only, and reusing it keeps the identifying
    user agent, the per-host serial pacing and the host locks that make repeated probing polite.
    What reuse also brings is `follow_redirects=True`, so the status this sees may belong to a
    resource the stored URL was sent to rather than the posting itself — `FetchFailure.redirected`
    is forwarded for exactly that reason, and `core/liveness.py` decides what it means.

    A Workday posting page is asked about through its CXS endpoint instead, because the page
    answers 200 whether or not the requisition is open (`core/liveness.py`). An Oracle HCM posting
    page is asked through its requisition detail resource, for the same reason (D-648), and a
    LinkedIn job-view page through the guest `jobPosting` endpoint (D-653) — only when the user
    has enabled the LinkedIn lane, because that endpoint is the lane's opt-in request (D-290).

    D-684 adds three more, each measured against same-host open and closed controls: an ADP
    recruitment page is asked through ADP's public requisition resource (the page is one shell for
    every jobId); a SmartRecruiters posting is asked through its API's `active` flag first and, if
    that says nothing, through its page exactly as before; an Eightfold position page is fetched as
    before and, when it carries the tenant's `pcsx-data` blob, its `position_details` is asked.
    """
    fetcher = Fetcher(settings.model_copy(update={"retry_attempts": 1}))
    linkedin_fetcher = Fetcher(
        settings.model_copy(update={"retry_attempts": _LINKEDIN_GUEST_ATTEMPTS})
    )
    linkedin_refused = 0
    ask_linkedin_guest = asks_linkedin_guest(settings)

    def probe_workday(posting_id: int, cxs_url: str) -> Liveness:
        try:
            result = fetcher.get(cxs_url, headers={"Accept": "application/json"})
        except FetchFailure as exc:
            if exc.status_code is None:
                return verdict_for_failure(posting_id, None, str(exc))
            return verdict_for_workday_cxs(
                posting_id, exc.status_code, exc.body, redirected=exc.redirected
            )
        except Exception as exc:  # noqa: BLE001 - any transport fault is `unknown`, never `dead`
            return verdict_for_failure(posting_id, None, f"{type(exc).__name__}: {exc}")
        verdict = verdict_for_workday_cxs(posting_id, result.status_code, result.content)
        if moved(result.final_url, cxs_url):  # the verdict stands; the text may be another job's
            return verdict
        return _with_ad(verdict, result.content, _workday_ad)

    def probe_oracle(posting_id: int, details_url: str) -> Liveness:
        try:
            result = fetcher.get(details_url, headers={"Accept": "application/json"})
        except FetchFailure as exc:
            if exc.status_code is None:
                return verdict_for_failure(posting_id, None, str(exc))
            # An employer's front end answers a missing requisition with an empty `items`, so its
            # 404 is the front end no longer proxying the resource, not a death (T382 follow-up b).
            front_end = (urlsplit(details_url).hostname or "").lower() in FRONT_END_HOSTS
            if front_end and exc.status_code in GONE_STATUSES and not exc.redirected:
                return verdict_for_failure(posting_id, None, str(exc))
            return verdict_for_oracle_details(
                posting_id, exc.status_code, exc.body, redirected=exc.redirected
            )
        except Exception as exc:  # noqa: BLE001 - any transport fault is `unknown`, never `dead`
            return verdict_for_failure(posting_id, None, f"{type(exc).__name__}: {exc}")
        # An empty `items` is a death only from the resource asked about, so a 200 that came from
        # somewhere else carries the redirect rule too. The query is compared as well, because the
        # requisition's identity lives there; decoded, so a re-encoded `;` or `,` is not a move.
        final, asked = urlsplit(result.final_url), urlsplit(details_url)
        moved = bool(result.final_url) and (
            (final.hostname, final.path, unquote(final.query))
            != (asked.hostname, asked.path, unquote(asked.query))
        )
        verdict = verdict_for_oracle_details(
            posting_id, result.status_code, result.content, redirected=moved
        )
        if moved:
            return verdict
        return _with_ad(
            verdict, result.content, lambda content: oracle_ad_html(content, details_url)
        )

    def probe_linkedin(posting_id: int, guest_url: str) -> Liveness:
        nonlocal linkedin_refused
        patient = linkedin_refused < _LINKEDIN_REFUSED_IN_A_ROW
        try:
            result = (linkedin_fetcher if patient else fetcher).get(
                guest_url, min_host_delay=_LINKEDIN_GUEST_DELAY_SECONDS
            )
        except FetchFailure as exc:
            # A 404 is LinkedIn answering; a 429, a 999 or no answer at all is not.
            linkedin_refused = 0 if exc.status_code in GONE_STATUSES else linkedin_refused + 1
            if exc.status_code is None:
                verdict = verdict_for_failure(posting_id, None, str(exc))
            else:
                verdict = verdict_for_linkedin_guest(
                    posting_id, exc.status_code, exc.body, redirected=exc.redirected
                )
            status = exc.observed_status if exc.observed_status is not None else exc.status_code
            return replace(verdict, linkedin_guest=LinkedInGuestObservation(status))
        except Exception as exc:  # noqa: BLE001 - any transport fault is `unknown`, never `dead`
            verdict = verdict_for_failure(posting_id, None, f"{type(exc).__name__}: {exc}")
            return replace(verdict, linkedin_guest=LinkedInGuestObservation(None))
        linkedin_refused = 0
        moved = bool(result.final_url) and urlsplit(result.final_url)[:3] != urlsplit(guest_url)[:3]
        verdict = verdict_for_linkedin_guest(
            posting_id, result.status_code, result.content, redirected=moved
        )
        if not moved:
            verdict = _with_ad(verdict, result.content, description_html)
        return replace(verdict, linkedin_guest=LinkedInGuestObservation(result.status_code))

    def moved(final_url: str, asked: str) -> bool:
        """Whether a 200 came from somewhere other than the resource asked about. The query is
        compared decoded, because the requisition's identity can live there."""
        final, wanted = urlsplit(final_url), urlsplit(asked)
        return bool(final_url) and (
            (final.hostname, final.path, unquote(final.query))
            != (wanted.hostname, wanted.path, unquote(wanted.query))
        )

    def ask_json(
        posting_id: int,
        resource_url: str,
        classify: Callable[..., Liveness],
        read_ad: Callable[[bytes], str | None] = lambda _content: None,
    ) -> Liveness:
        """One GET of a JSON resource, classified by `classify(posting_id, status, body,
        redirected=...)`. A transport fault is `unknown`; every non-200 reaches `classify` with its
        body, because a wall and an application's own 404 are told apart by the body."""
        try:
            result = fetcher.get(resource_url, headers={"Accept": "application/json"})
        except FetchFailure as exc:
            if exc.status_code is None:
                return verdict_for_failure(posting_id, None, str(exc))
            return classify(posting_id, exc.status_code, exc.body, redirected=exc.redirected)
        except Exception as exc:  # noqa: BLE001 - any transport fault is `unknown`, never `dead`
            return verdict_for_failure(posting_id, None, f"{type(exc).__name__}: {exc}")
        redirected = moved(result.final_url, resource_url)
        verdict = classify(
            posting_id, result.status_code, result.content, redirected=redirected
        )
        return verdict if redirected else _with_ad(verdict, result.content, read_ad)

    def fetch_page(
        posting_id: int, url: str, *, gone: frozenset[int] = GONE_STATUSES
    ) -> tuple[Liveness, FetchResult | None]:
        """The plain page probe, plus the response when there was one. A gone-status outside
        `gone` is not passed on, so it reads as any other failed fetch: `unknown`."""
        try:
            result = fetcher.get(url)
        except FetchFailure as exc:
            status = None if exc.status_code in GONE_STATUSES - gone else exc.status_code
            return (
                verdict_for_failure(posting_id, status, str(exc), redirected=exc.redirected),
                None,
            )
        except Exception as exc:  # noqa: BLE001 - any transport fault is `unknown`, never `dead`
            # Deliberately broad. The whole point is that nothing except an explicit gone-status
            # withholds a lead, so an unforeseen client error must not become a silent veto.
            return verdict_for_failure(posting_id, None, f"{type(exc).__name__}: {exc}"), None
        return verdict_for_status(posting_id, result.status_code), result

    def probe_eightfold(posting_id: int, url: str, host: str, position_id: str) -> Liveness:
        verdict, page = fetch_page(posting_id, url)
        if page is None or verdict.verdict != "alive":
            return verdict
        try:
            domain, api = board_api(page.content)
        except ValueError:
            return verdict  # not an Eightfold career page: today's reading of the page stands
        # A legacy SmartApply tenant (D-706) has no `position_details`; it is asked through its
        # own detail resource, which has its own answer shapes.
        classify = (
            verdict_for_eightfold_legacy_job if api.legacy else verdict_for_eightfold_position
        )
        # The page's 200 is no evidence here (a closed position serves it), so an API answer that
        # says nothing is `unknown`, not the page's `alive`: that would clear earned strikes.
        return ask_json(
            posting_id,
            api.detail_url(host, domain, position_id),
            lambda pid, status, body, *, redirected: classify(
                pid, status, body, position_id=position_id, redirected=redirected
            ),
            (lambda _content: None) if api.legacy else eightfold_ad_html,
        )

    def probe(posting_id: int, url: str) -> Liveness:
        try:
            page = unwrapped_redirect(url)
            cxs_url = cxs_job_url(page)
            details_url = None if cxs_url is not None else details_url_for_page(page)
        except ValueError as exc:  # a stored URL that does not parse can be asked nothing
            return verdict_for_failure(posting_id, None, f"unparseable URL: {exc}")
        if cxs_url is not None:
            return probe_workday(posting_id, cxs_url)
        if details_url is not None:
            return probe_oracle(posting_id, details_url)
        guest_url = guest_posting_url(url) if ask_linkedin_guest else None
        if guest_url is not None:
            return probe_linkedin(posting_id, guest_url)
        embedded = embedded_job_url(page)
        if embedded is not None:
            embed_url, ashby_id = embedded
            verdict, result = fetch_page(posting_id, embed_url)
            if result is None:
                return verdict
            verdict = verdict_for_ashby_job(
                posting_id, result.content, job_id=ashby_id, embed_url=embed_url
            )
            if moved(result.final_url, embed_url):
                return verdict
            return _with_ad(
                verdict, result.content, lambda content: embedded_ad_html(content, ashby_id)
            )
        job = job_api_target(page) or own_site_job_api_target(page)
        if job is not None:
            job_url, job_id = job
            return ask_json(
                posting_id,
                job_url,
                lambda pid, status, body, *, redirected: verdict_for_greenhouse_job(
                    pid, status, body, job_id=job_id, redirected=redirected
                ),
                _greenhouse_ad,
            )
        requisition_url = requisition_url_for_page(url)
        if requisition_url is not None:
            return ask_json(posting_id, requisition_url, verdict_for_adp_requisition)
        posting = posting_api_target(url)
        if posting is not None:
            api_url, posting_ref = posting
            flagged = ask_json(
                posting_id,
                api_url,
                lambda pid, status, body, *, redirected: verdict_for_smartrecruiters_posting(
                    pid, status, body, posting_ref=posting_ref, redirected=redirected
                ),
            )
            if flagged.withholds:
                return flagged
            # `active: true` is not `alive` (core/liveness.py): the page decides, as it always did.
        # T382 part (2): a watched Eightfold board's exact posting page is answered from the
        # store when a lookup was supplied — the page is one 200 shell for every id. Checked on
        # the UNWRAPPED page, and before the page probe below, whose answer could only say
        # `alive` for a job its own board has closed. No stored posting (or no board) falls
        # through unchanged.
        if board_status is not None:
            unwrapped = position_page_target(page)
            if unwrapped is not None:
                board_host, board_ref = unwrapped
                # Fix round 2: ANY exception from the store lookup — a DB fault such as
                # "database is locked", a driver error — reads `unknown`/`refetch_error` with
                # the fault in the detail, like every fetch fault, and never escapes the
                # prober: `check_leads` has no handler, so one raised lookup would abort the
                # whole run (and the death sweep with it). Deliberately broad, for the same
                # reason `fetch_page`'s is: nothing except an explicit gone-answer may
                # withhold a lead.
                try:
                    stored = board_status(board_host, board_ref)
                except Exception as exc:  # noqa: BLE001 - any lookup fault is `unknown`
                    return verdict_for_failure(
                        posting_id, None, f"board lookup {type(exc).__name__}: {exc}"
                    )
                if stored is not None:
                    return verdict_for_board_status(posting_id, stored, board_host, board_ref)
        position = position_page_target(url)
        if position is not None:
            return probe_eightfold(posting_id, url, *position)
        apple_id = detail_position_id(page)
        if apple_id is not None:
            # T382, D-753: the page itself, unwrapped, read for its data. A gone-status keeps its
            # ordinary meaning here, as it always had on this host.
            verdict, result = fetch_page(posting_id, page)
            if result is None:
                return verdict
            try:
                blob = hydration_data(result.content)
            except ValueError:
                blob = {}
            # A route that failed to load leaves `loaderData` root-only and records `errors`: that
            # is an outage, not a closed job, so a blob with errors is read as unreadable, unless
            # the error is the route's own 404 for the job.
            errors = blob.get("errors")
            readable = errors is None or apple_route_not_found(errors)
            loader = blob.get("loaderData") if readable else None
            return verdict_for_apple_detail(
                posting_id, result.status_code, loader if isinstance(loader, dict) else None,
                redirected=detail_position_id(result.final_url) != apple_id,
            )
        host = (urlsplit(page).hostname or "").lower()
        if host in _DIRECT_PAGE_HOSTS:
            return fetch_page(posting_id, page, gone=_DIRECT_PAGE_GONE)[0]
        if host in PAGE_CLOSED_MARKERS:
            gone = PAGE_CLOSED_MARKERS[host].gone_statuses
            verdict, result = fetch_page(posting_id, page, gone=gone)
            if result is None:
                return verdict
            return verdict_for_marked_page(
                posting_id, result.status_code, result.content, page, result.final_url, host=host
            )
        verdict, result = fetch_page(posting_id, url)
        if result is None:
            return verdict_for_moved_page(verdict)
        verdict = verdict_for_job_page(posting_id, result.content, url, result.final_url)
        # Another page's text is not this job's, so a redirected answer keeps its verdict only.
        if moved(result.final_url, url):
            return verdict
        return _with_ad(verdict, result.content, _page_ad)

    return probe


def check_leads(
    engine: Engine,
    posting_ids: Sequence[int],
    *,
    prober: LivenessProber,
    indeed_prober: IndeedStatusProber | None = None,
    workers: int = 1,
    console: Console | None = None,
    indeed_requests: int = INDEED_SHORTLIST_REQUESTS,
    ads_as_pages: bool = True,
) -> dict[int, Liveness]:
    """Probe each posting once, answers in the order given. Reads URLs; writes nothing, ever.

    A lead whose page is an Indeed ad is asked by key when `indeed_prober` is given (D-800): the
    page refuses this client, so a new Indeed lead was delivered without an answer. At most
    `indeed_requests` requests are made that way. An ad past them is asked as a page, or with
    `ads_as_pages=False` is answered `unknown` with no request at all (T511)."""
    if not posting_ids:
        return {}
    with engine.connect() as conn:
        # NOT chunked, and that is a precondition rather than an oversight: `posting_ids` is
        # `ranked.visible`, which `runner.py` bounds by `top_n` because it calls
        # `rank_open_postings` with every `include_*` at its False default, or a refill batch
        # of three per open place (T511). Open ONE of those
        # flags from the pipeline and `visible` becomes corpus-scaled — ~19k — and this binds
        # past SQLite's parameter cap and dies exactly as run 70 did (D-287/D-289). If that
        # ever changes, this needs `store.param_chunks.id_chunks` like the rest.
        urls = {
            int(row.id): asked_url(row.url, row.destination)
            for row in conn.execute(
                select(
                    postings.c.id,
                    postings.c.url,
                    verified_application_url().label("destination"),
                ).where(postings.c.id.in_(posting_ids))
            ).all()
        }
    results = {
        posting_id: verdict_without_url(posting_id)
        for posting_id in posting_ids
        if not urls.get(posting_id)
    }
    progress = StageProgress("shortlist probe", len(posting_ids), console=console)
    ads = [(pid, urls[pid]) for pid in posting_ids if pid not in results and _is_ad(urls[pid])]
    if indeed_prober is not None:
        by_key = ads[: indeed_requests * STATUS_KEYS_PER_REQUEST]
        for start in range(0, len(by_key), STATUS_KEYS_PER_REQUEST):
            chunk = by_key[start : start + STATUS_KEYS_PER_REQUEST]
            results |= indeed_answers(chunk, indeed_prober)
    if not ads_as_pages:
        results |= {
            pid: verdict_for_failure(pid, None, "Indeed ad not asked: no status request left")
            for pid, _url in ads
            if pid not in results
        }
    progress.advance(len(results))
    questions = [(pid, urls[pid]) for pid in posting_ids if pid not in results]
    for posting_id, _url, answer, _seconds in ask_side_by_side(
        questions, prober, workers=workers
    ):
        results[posting_id] = answer
        progress.advance(item=str(posting_id))
    progress.finish()
    return {posting_id: results[posting_id] for posting_id in posting_ids}

__all__ = [
    "IndeedStatusProber",
    "LivenessProber",
    "ask_side_by_side",
    "asked_url",
    "build_indeed_prober",
    "build_prober",
    "check_leads",
    "indeed_answers",
]
