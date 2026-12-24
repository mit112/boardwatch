"""SmartRecruiters provider (live-verified 2026-08-01).

The FIRST multi-endpoint provider. api.smartrecruiters.com/v1/companies/{slug}/postings
returns metadata ONLY — no descriptions — so each posting needs a second request to
/postings/{id} for jobAd.sections. `limit` clamps server-side to 100; pagination is
offset/limit/totalFound.

Four properties drive this design:

1. DEAD IS UNREACHABLE. An unknown org returns 200 with totalFound:0, byte-identical
   to a real empty board; the public careers host also 200s for garbage. A typo is
   therefore indistinguishable from an empty board, and healthcheck can only ever
   return OK/EMPTY/ERROR/UNREACHABLE. `companies add` warns about this explicitly.
2. DETAIL FETCHES ARE BOUNDED AND SKIPPED. Per-host pacing defaults to 1s and every
   SmartRecruiters board shares one host lock, so we fetch details only for postings
   NOT in request.known_posting_ids, capped by request.detail_budget. Consequence:
   bodies are fetched once and never refreshed. That loses nothing real — the list
   ETag cannot detect description-only edits anyway, because the list carries none.
3. SUBSET DETAILS, FULL INVENTORY. Because we skip known postings, snapshot.postings
   is only the newly-fetched subset. snapshot.listed_ids carries the FULL live board
   (every listed id minus any a detail confirmed inactive) so apply_board does not
   treat known postings as missing and close them (see scan/apply.py _process_missing).
4. SLUGS ARE CASE-INSENSITIVE. normalize_slug lowercases (applied to BOTH the
   provider:slug and pasted-URL forms in core.board_urls) so `Visa` and `visa`
   cannot become two companies rows watching one board under UNIQUE(provider, slug).
   The host serves ONE URL shape, so no slug_from_path is needed.

companyDescription is deliberately EXCLUDED from body_text: it is identical boilerplate
across a company's whole board and would pollute content_hash (revision detection).
SmartRecruiters section text is HTML; html_to_text() IS on this path.
Empty sections yield an empty body_text — observed on live active postings, not an error.
`fetch_board` must never raise: every JSON level is validated as dict/list before use.
Salary is never mined (D19).
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any

from boardwatch.core.clock import to_naive_utc
from boardwatch.core.html_text import html_to_text, unescape_html_field
from boardwatch.core.models import BoardRequest, BoardSnapshot, RawPosting, RemotePolicy
from boardwatch.core.politeness import Fetcher, FetchFailure
from boardwatch.providers.base import (
    GONE_STATUSES,
    MAX_GONE_DETAILS,
    BoardHealth,
    apply_listing_gate,
    detail_phase_failed_board,
    detail_phase_stops,
    has_id,
    head_shadow,
    health_from_failure,
    split_page_url,
)

_PAGE_LIMIT = 100  # server-side maximum; a larger request is silently clamped
_BODY_SECTIONS = ("jobDescription", "qualifications", "additionalInformation")


_POSTING_HOST = "jobs.smartrecruiters.com"
# `/{Company}/{postingId}[-slug]`. The company token is the identifier the public API takes in its
# path, so it is held to a plain identifier rather than quoted; the id is the long numeric one.
_POSTING_PATH = re.compile(r"^/([A-Za-z0-9][A-Za-z0-9_-]{0,99})/(\d{6,20})(?:-[^/]*)?$")


def posting_api_target(url: str) -> tuple[str, str] | None:
    """`(detail API URL, posting id)` for one posting's public page, or None if `url` is not one.

    The liveness probe asks the API's `active` flag before the page (D-684). Exactly the page
    shape the board scan stores and nothing looser: any other path, a different host, or an
    identifier outside a plain token is None and keeps the plain page probe.
    """
    parts = split_page_url(url)
    if parts is None or parts.scheme != "https" or parts.hostname != _POSTING_HOST:
        return None
    if parts.port is not None:
        return None
    if parts.username or parts.password:
        return None
    match = _POSTING_PATH.match(parts.path)
    if match is None:
        return None
    company, posting_id = match.group(1).lower(), match.group(2)
    api = f"https://api.smartrecruiters.com/v1/companies/{company}/postings/{posting_id}"
    return api, posting_id


def _failed(
    url: str, error: str, *, board_reported_total: int | None = None,
    board_enumerated: int | None = None, detail_deferred: int | None = None,
    released_after: datetime | None = None,
) -> BoardSnapshot:
    """A failed snapshot. A board whose every detail failed also carries its listing counts
    (T252): the cap's verdict for a board its clock cut at the first detail takes the provider's
    counts, and these are all it has. Every other failure happens before there is a listing."""
    return BoardSnapshot(
        status="failed", postings=[], url=url, observed_validators=None, error=error,
        board_reported_total=board_reported_total, board_enumerated=board_enumerated,
        detail_deferred=detail_deferred, released_after=released_after,
    )


def _json_object(content: bytes) -> dict[str, Any] | None:
    """Parsed JSON iff it is an object, else None. Never raises."""
    try:
        obj = json.loads(content)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


class SmartRecruitersProvider:
    name = "smartrecruiters"
    # Skips the detail read for an id the store holds open (T350): the scan loads the set only
    # for a provider that declares this.
    reads_known_ids = True
    # Discards rows through the listing gate unstored, so its validators are bound to the gate's
    # key (T355).
    gates_listings = True
    board_hosts: tuple[str, ...] = ("jobs.smartrecruiters.com",)

    @staticmethod
    def normalize_slug(slug: str) -> str:
        return slug.lower()

    def board_url(self, slug: str) -> str:
        return (
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
            f"?limit={_PAGE_LIMIT}&offset=0"
        )

    def _page_url(self, slug: str, offset: int, released_after: datetime | None = None) -> str:
        """One listing page; with `released_after` (T348), on EVERY page, so an offset counts
        within the window's own `totalFound` and never into the whole board."""
        window = ""
        if released_after is not None:
            window = f"&releasedAfter={_released_after(released_after)}"
        return (
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
            f"?limit={_PAGE_LIMIT}&offset={offset}{window}"
        )

    def _detail_url(self, slug: str, posting_id: str) -> str:
        return f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{posting_id}"

    def fetch_board(self, fetcher: Fetcher, request: BoardRequest) -> BoardSnapshot:
        """The whole board, or with `request.released_after` only the postings released after it
        (T348): a window. A window that drained is `head`; it closes nothing and states no board
        totals, and `snapshot.url` stays the canonical board URL, whose validators it never
        touches (the coordinator sends none to an armed board)."""
        window = request.released_after
        first_url = request.url if window is None else self._page_url(request.slug, 0, window)
        try:
            result = fetcher.get(first_url, validators=request.validators)
        except FetchFailure as exc:
            # No `dead`: an unknown organization answers 200 and empty here, so a 404 is CDN or WAF
            # trouble (`healthcheck`), and it must never count toward a board having moved.
            return _failed(request.url, str(exc), released_after=window)
        if result.not_modified:
            return BoardSnapshot(
                status="unchanged", postings=[], url=request.url,
                observed_validators=None, error=None,
            )

        payload = _json_object(result.content)
        if payload is None or not isinstance(payload.get("content"), list):
            return _failed(
                request.url, "invalid board payload: missing 'content' list", released_after=window
            )
        try:
            total = max(0, int(payload["totalFound"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            return _failed(
                request.url, "invalid board payload: missing 'totalFound'", released_after=window
            )
        listed: list[dict[str, Any]] = [e for e in payload["content"] if isinstance(e, dict)]
        page_ends = [len(listed)]  # len(listed) after each page read: the head-scan shadow's pages

        errors: list[str] = []
        offset = _PAGE_LIMIT
        while len(listed) < total and offset < total:
            try:
                page = fetcher.get(self._page_url(request.slug, offset, window))
            except FetchFailure as exc:
                errors.append(f"page at offset {offset}: {exc}")
                break
            page_obj = _json_object(page.content)
            if page_obj is None or not isinstance(page_obj.get("content"), list):
                errors.append(f"page at offset {offset}: invalid payload")
                break
            listed.extend(e for e in page_obj["content"] if isinstance(e, dict))
            page_ends.append(len(listed))
            offset += _PAGE_LIMIT

        listed_ids = {str(e["id"]) for e in listed if has_id(e.get("id"))}
        if len(listed_ids) < total:
            errors.append(
                f"incomplete listing: collected {len(listed_ids)} of {total} postings; "
                "treating as partial so unseen postings are not closed"
            )

        budget = request.detail_budget
        unseen = [
            e for e in listed
            if has_id(e.get("id")) and str(e["id"]) not in request.known_posting_ids
        ]
        if window is not None:
            # Postings released while the window pages shift its offsets, so a window repeats rows
            # more often than a full listing: one detail per id, before the budget is spent.
            first: dict[str, dict[str, Any]] = {}
            for entry in unseen:
                first.setdefault(str(entry.get("id")), entry)
            unseen = list(first.values())
        unseen, gated = apply_listing_gate(request, unseen, _listing_fields)
        shadow = head_shadow(
            listed, page_ends, {str(e.get("id")) for e in unseen},
            lambda e: str(e.get("id")), _listed_day,
        )
        # Captured BEFORE the detail-budget slice below rebinds `unseen`, so detail_deferred
        # reflects what the budget actually cut, not the post-truncation length (D-271).
        unseen_before_truncation = unseen
        if len(unseen) > budget:
            errors.append(
                f"detail budget of {budget} exceeded ({len(unseen)} unseen postings); "
                "raise detail_fetch_budget or rescan"
            )
            unseen = unseen[:budget]

        postings: list[RawPosting] = []
        detail_failures = 0
        first_failure: str | None = None
        gone = 0  # failures that say only that the job is gone
        inactive_ids: set[str] = set()
        for index, entry in enumerate(unseen):
            # T243: past here the board's clock could fail the board and discard every detail
            # already fetched; defer the rest instead (see workday.py).
            if detail_phase_stops(
                fetcher, kept=bool(postings), left=len(unseen) - index, errors=errors
            ):
                unseen = unseen[:index]
                break
            posting_id = str(entry.get("id"))
            try:
                detail_res = fetcher.get(self._detail_url(request.slug, posting_id))
            except FetchFailure as exc:
                detail_failures += 1
                gone += exc.status_code in GONE_STATUSES
                errors.append(f"posting {posting_id} detail: {exc}")
                first_failure = first_failure or errors[-1]
                continue
            detail = _json_object(detail_res.content)
            if detail is None:
                detail_failures += 1
                errors.append(f"posting {posting_id} detail: malformed payload")
                first_failure = first_failure or errors[-1]
                continue
            if detail.get("active") is False:
                inactive_ids.add(posting_id)
                continue
            try:
                postings.append(parse_posting(entry, detail))
            except Exception as exc:  # per-posting isolation
                errors.append(f"posting {posting_id}: {exc}")

        # A window's `totalFound` and ids are the slice's, never the board's (see `BoardSnapshot`).
        board_total = total if window is None else None
        board_enumerated = len(listed_ids) if window is None else None
        if detail_phase_failed_board(attempted=len(unseen), unread=detail_failures, gone=gone):
            return _failed(
                request.url, f"all {len(unseen)} detail fetches failed; {first_failure}",
                board_reported_total=board_total, board_enumerated=board_enumerated,
                detail_deferred=len(unseen_before_truncation) - len(unseen),
                released_after=window,
            )

        # The live inventory for _process_missing (C1): every listed id minus those a
        # detail confirmed inactive. Known/skipped ids stay in it so they are not closed.
        board_ids = frozenset(listed_ids - inactive_ids)
        if errors:
            # Closing an absent job depends on the LISTING having been read whole, which a few gone
            # details say nothing against. Workday remembers a dead job and stops asking here; this
            # provider asks again every scan, so `partial` would mean no closes and no watermark for
            # ever. A window stays partial: its watermark holds, so a job whose page was not up yet
            # is asked for again.
            only_gone = window is None and len(errors) == gone <= MAX_GONE_DETAILS
            status = "complete" if only_gone else "partial"
            error = f"{len(errors)} issue(s): " + "; ".join(errors[:3])
        else:
            status, error = ("complete" if window is None else "head"), None
        return BoardSnapshot(
            status=status,
            postings=postings,
            url=request.url,
            observed_validators=result.observed_validators,
            error=error,
            listed_ids=board_ids,
            board_reported_total=board_total,
            # DISTINCT ids, not len(listed): `listed` carries id-less rows and cross-page
            # duplicates, so it made `total - board_enumerated` read 0 on exactly the boards
            # whose id-less rows the subtraction exists to expose (D-271).
            board_enumerated=board_enumerated,
            detail_deferred=len(unseen_before_truncation) - len(unseen),
            gated_listings=gated,
            listing_pages=shadow.listing_pages,
            # The head-scan shadow and the date runs describe a full listing, never a window.
            head_pages=shadow.head_pages if window is None else None,
            head_missed=shadow.head_missed if window is None else None,
            listing_runs=shadow.listing_runs if window is None else None,
            released_after=window,
        )

    def fetch_posting(
        self, fetcher: Fetcher, slug: str, provider_posting_id: str
    ) -> RawPosting | None:
        """One posting re-read from its detail endpoint (`postings refetch`). None on a 404 or
        on `active: false`, the same signal `fetch_board` drops a posting for.

        The detail payload is passed as BOTH halves of `parse_posting`: it carries every key
        that function reads off the listed row (`id`, `name`, `company`, `department`,
        `releasedDate`, `location`), and paging the whole listing to find one row would cost
        a request per hundred postings for fields the detail already states.
        """
        try:
            result = fetcher.get(self._detail_url(slug, provider_posting_id))
        except FetchFailure as exc:
            if exc.status_code == 404:
                return None
            raise
        detail = _json_object(result.content)
        if detail is None:
            raise ValueError("detail payload is not an object")
        if detail.get("active") is False:
            return None
        return parse_posting(detail, detail)

    def healthcheck(self, fetcher: Fetcher, slug: str) -> BoardHealth:
        """NOTE: DEAD is unreachable here — an unknown org returns 200/totalFound:0. A real
        404 (CDN/WAF blip, malformed slug, future API change) must classify as ERROR, not
        DEAD, so dead_status is set to a sentinel no real HTTP status can equal."""
        try:
            result = fetcher.get(self.board_url(slug))
        except FetchFailure as exc:
            return health_from_failure(exc, dead_status=-1)
        payload = _json_object(result.content)
        if payload is None or not isinstance(payload.get("content"), list):
            return BoardHealth.ERROR
        return BoardHealth.OK if payload["content"] else BoardHealth.EMPTY


def parse_posting(listed: dict[str, Any], detail: dict[str, Any]) -> RawPosting:
    posting_id = str(listed["id"])
    title = str(listed.get("name") or detail.get("name") or "").strip()
    if not title:
        raise ValueError("empty title")
    location = detail.get("location") or listed.get("location") or {}
    department = (listed.get("department") or {}).get("label")
    identifier = str((listed.get("company") or {}).get("identifier") or "")
    url = str(
        detail.get("postingUrl")
        or f"https://jobs.smartrecruiters.com/{identifier}/{posting_id}"
    )
    return RawPosting(
        provider_posting_id=posting_id,
        title=title,
        url=url,
        locations=_locations(location),
        department=str(department) if department else None,
        remote_policy=_remote_policy(location),
        posted_at=_iso_to_naive_utc(listed.get("releasedDate") or detail.get("releasedDate")),
        updated_at=None,  # no update field observed on either endpoint
        body_text=_body_text(detail),
        raw_json={"listed": listed, "detail": detail},
    )


def _released_after(instant: datetime) -> str:
    """The form the API was verified with (`2026-11-21T00:00:00.000Z`), from a naive UTC instant."""
    return instant.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _listed_day(entry: dict[str, Any], today: date) -> date | None:
    """The listing's `releasedDate` as a UTC date, or None when it cannot be read (fresh)."""
    released = _iso_to_naive_utc(entry.get("releasedDate"))
    return None if released is None else released.date()


def _listing_fields(entry: dict[str, Any]) -> tuple[str, str, list[str], RemotePolicy]:
    location = entry.get("location") or {}
    return (
        str(entry.get("id")),
        str(entry.get("name") or "").strip(),
        _locations(location),
        _remote_policy(location),
    )


def _body_text(detail: dict[str, Any]) -> str:
    """jobDescription + qualifications + additionalInformation, in that fixed order.
    companyDescription is EXCLUDED (boilerplate; would pollute content_hash)."""
    sections = (detail.get("jobAd") or {}).get("sections") or {}
    parts: list[str] = []
    for key in _BODY_SECTIONS:
        markup = str((sections.get(key) or {}).get("text") or "").strip()
        text = html_to_text(unescape_html_field(markup))
        if text:
            parts.append(text)
    return "\n\n".join(parts)


def _locations(location: dict[str, Any]) -> list[str]:
    full = location.get("fullLocation")
    if full:
        return [str(full)]
    parts = [location.get("city"), location.get("region"), location.get("country")]
    label = ", ".join(str(p) for p in parts if p)
    return [label] if label else []


def _remote_policy(location: dict[str, Any]) -> RemotePolicy:
    """SmartRecruiters exposes remote and hybrid as separate booleans."""
    if location.get("remote"):
        return "remote"
    if location.get("hybrid"):
        return "hybrid"
    return "unknown"


def _iso_to_naive_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return to_naive_utc(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
    except ValueError:
        return None
