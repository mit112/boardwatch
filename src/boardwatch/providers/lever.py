"""Lever provider (§3.3, Appendix A live-verified 2026-06-10).

api.lever.co/v0/postings/{slug}?mode=json returns a JSON ARRAY of postings
(not an object). A body is descriptionPlain, then each entry of `lists`, then
additionalPlain, the order the posting page shows them. `lists` is where employers
put requirements and qualifications, and its `content` is HTML, so only that part
goes through html_to_text() (D-667). createdAt is epoch MILLISECONDS. Salary
text may appear in additionalPlain and is NEVER mined (D19): Lever writes no
salary_* columns. A board hosted in the EU (jobs.eu.lever.co) answers only on
api.eu.lever.co and 404s on the US host, so a 404 is asked there once more and a
board is dead only when both say so (T445).
Dead board = 404 {"ok":false,"error":"Document not found"};
empty-but-live = 200 [].
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from boardwatch.core.clock import to_naive_utc
from boardwatch.core.html_text import html_to_text, unescape_html_field
from boardwatch.core.models import (
    BoardRequest,
    BoardSnapshot,
    RawPosting,
    RemotePolicy,
    ResponseValidators,
)
from boardwatch.core.politeness import Fetcher, FetchFailure, FetchResult
from boardwatch.providers.base import BoardHealth, count_listed_ids, has_id, health_from_failure

_US_API = "https://api.lever.co/"
_EU_API = "https://api.eu.lever.co/"


class LeverProvider:
    name = "lever"
    board_hosts: tuple[str, ...] = ("jobs.lever.co", "jobs.eu.lever.co")

    def board_url(self, slug: str) -> str:
        return f"{_US_API}v0/postings/{slug}?mode=json"

    def fetch_board(self, fetcher: Fetcher, request: BoardRequest) -> BoardSnapshot:
        try:
            result = _get_either_region(fetcher, request.url, request.validators)
        except FetchFailure as exc:
            return BoardSnapshot(
                status="failed", postings=[], url=request.url,
                observed_validators=None, error=str(exc), dead=exc.status_code == 404,
            )
        if result.not_modified:
            return BoardSnapshot(
                status="unchanged", postings=[], url=request.url,
                observed_validators=None, error=None,
            )
        snapshot = self.parse_payload(result.content, url=request.url)
        return snapshot.model_copy(update={"observed_validators": result.observed_validators})

    def parse_payload(self, content: bytes, *, url: str) -> BoardSnapshot:
        """The complete decode -> BoardSnapshot path (observed_validators is set by the caller).

        Split out of fetch_board, mirroring ashby's method of the same name, so a caller that
        already holds the response bytes can reuse this provider's parsing without a second
        request -- the hiring.cafe lane resolves a body-inlined board that way, because it has
        to issue the GET itself to send the identifying UA a provider host is owed.
        """
        try:
            raw_postings = json.loads(content)
            if not isinstance(raw_postings, list):
                raise TypeError("Lever board payload is not a JSON array")
        except (ValueError, RecursionError, TypeError) as exc:
            return BoardSnapshot(
                status="failed", postings=[], url=url,
                observed_validators=None, error=f"invalid board payload: {exc}",
            )
        postings: list[RawPosting] = []
        errors: list[str] = []
        for raw in raw_postings:
            try:
                postings.append(parse_posting(raw))
            except Exception as exc:  # per-posting isolation: positive evidence retained
                pid = raw.get("id", "?") if isinstance(raw, dict) else "?"
                errors.append(f"posting {pid}: {exc}")
        if errors and not postings and raw_postings:
            status, error = "failed", f"all {len(raw_postings)} postings failed to parse"
        elif errors:
            status = "partial"
            error = (
                f"{len(errors)} of {len(raw_postings)} postings failed to parse: "
                + "; ".join(errors[:3])
            )
        else:
            status, error = "complete", None
        return BoardSnapshot(
            status=status,
            postings=postings,
            url=url,
            observed_validators=None,
            error=error,
            # This API states no total. None, deliberately — see D-271 and D-028.
            board_reported_total=None,
            board_enumerated=count_listed_ids(raw_postings, "id"),
            detail_deferred=0,
        )

    def healthcheck(self, fetcher: Fetcher, slug: str) -> BoardHealth:
        try:
            result = _get_either_region(fetcher, self.board_url(slug))
        except FetchFailure as exc:
            return health_from_failure(exc)  # transport -> UNREACHABLE, 404 -> DEAD, else ERROR
        try:
            postings = json.loads(result.content)
            if not isinstance(postings, list):
                raise TypeError
        except (ValueError, RecursionError, TypeError):
            return BoardHealth.ERROR
        return BoardHealth.OK if postings else BoardHealth.EMPTY


def _get_either_region(
    fetcher: Fetcher, url: str, validators: ResponseValidators | None = None
) -> FetchResult:
    """The board at `url`, or the EU host's copy when the US host answers 404.

    A failure there is the one raised: only its own 404 says the board is dead. The EU answer gives
    no validators, because the HTTP cache is keyed by the US url and that host never had the board.
    """
    try:
        return fetcher.get(url, validators=validators)
    except FetchFailure as exc:
        if exc.status_code != 404 or not url.startswith(_US_API):
            raise
    result = fetcher.get(_EU_API + url.removeprefix(_US_API))
    return replace(result, observed_validators=None)


def parse_posting(raw: dict[str, Any]) -> RawPosting:
    if not has_id(raw["id"]):
        raise ValueError("no usable id")
    posting_id = str(raw["id"])
    title = str(raw["text"]).strip()
    if not title:
        raise ValueError("empty title")
    categories = raw.get("categories") or {}
    all_locations = categories.get("allLocations")
    if isinstance(all_locations, list) and all_locations:
        locations = [str(loc) for loc in all_locations if loc]
    elif categories.get("location"):
        locations = [str(categories["location"])]
    else:
        locations = []
    team = categories.get("team")
    department = str(team) if team else None
    body_text = "\n\n".join(
        part
        for part in (raw.get("descriptionPlain"), *_list_sections(raw), raw.get("additionalPlain"))
        if part
    )
    remote_policy: RemotePolicy = (
        "remote" if any("remote" in loc.casefold() for loc in locations) else "unknown"
    )
    return RawPosting(
        provider_posting_id=posting_id,
        title=title,
        url=str(raw.get("hostedUrl") or ""),
        locations=locations,
        department=department,
        remote_policy=remote_policy,
        posted_at=_epoch_ms_to_naive_utc(raw.get("createdAt")),
        updated_at=_epoch_ms_to_naive_utc(raw.get("updatedAt")),
        body_text=body_text,
        raw_json=raw,
    )


def _list_sections(raw: dict[str, Any]) -> list[str]:
    """Each `lists` entry as its heading, then its items as text."""
    sections: list[str] = []
    for entry in raw.get("lists") or []:
        heading = str(entry.get("text") or "").strip()
        items = html_to_text(unescape_html_field(str(entry.get("content") or "")))
        sections.append("\n".join(part for part in (heading, items) if part))
    return sections


def _epoch_ms_to_naive_utc(value: Any) -> datetime | None:
    if not isinstance(value, (int, float)):
        return None
    return to_naive_utc(datetime.fromtimestamp(value / 1000, tz=UTC))
