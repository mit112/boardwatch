"""Greenhouse provider (§3.3, Appendix A; D25 capture-not-surface).

board_url includes content=true&pay_transparency=true in exactly that order —
the string is the http_cache key (D22), so the ordering is load-bearing.
The content field arrives HTML-escaped; it is unescaped once, then
html_to_text() produces body_text. pay_input_ranges is preserved inside
raw_json; salary_* scalars stay None for Greenhouse in v1 (D25).
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from boardwatch.core.clock import to_naive_utc
from boardwatch.core.html_text import html_to_text, unescape_html_field
from boardwatch.core.models import BoardRequest, BoardSnapshot, RawPosting, RemotePolicy
from boardwatch.core.politeness import Fetcher, FetchFailure
from boardwatch.providers.base import BoardHealth, count_listed_ids, has_id


def _meta_total(payload: dict[str, Any]) -> int | None:
    """`meta.total`, or None when the board stated nothing usable — never 0 as a stand-in.

    Present on both the content=true board URL and the cheaper _health_url shape (confirmed
    live: stripe 576, databricks 818), absent on some tenants. A metadata glitch must never
    fail the whole board over postings that parsed fine, so every rejection below returns None:

    - `bool` is excluded before the numeric check. `True` is an `int` in Python, so
      `meta: {"total": true}` used to persist `board_reported_total = 1` and a 500-job board
      read "500 held of 1 stated". `workday.py:_uncapped_total` already excludes it this way.
    - `int()` raises on NaN/Infinity, which `json.loads` accepts by default — the one numeric
      input that escaped the caller's try/except and failed the board outright.
    - `max(0, ...)` clamps, matching `workday.py` and `smartrecruiters.py`. A negative total is
      a bad parse or a bad scrape, and `reports/board_coverage.py` treats one as a contradiction;
      letting it through made a single malformed board unclassifiable.
    """
    meta = payload.get("meta")
    total_val = meta.get("total") if isinstance(meta, dict) else None
    if not isinstance(total_val, (int, float)) or isinstance(total_val, bool):
        return None
    try:
        return max(0, int(total_val))
    except (ValueError, OverflowError):  # NaN, Infinity
        return None


_HOSTED_HOSTS = frozenset({"job-boards.greenhouse.io", "boards.greenhouse.io"})
_HOSTED_JOB_PATH = re.compile(r"^/([A-Za-z0-9_-]+)/jobs/(\d{1,20})/?$")


# `job_api_target(url) is not None`, for a SQL predicate (T417). Narrower on purpose: no port and no
# userinfo. `test_guard_drain.py` holds the two together.
HOSTED_JOB_URL = (
    r"^(?i:https?://(?:job-boards|boards)\.greenhouse\.io)/[A-Za-z0-9_-]+/jobs/[0-9]{1,20}/?(?:[?#].*)?$"
)


def job_api_target(url: str) -> tuple[str, str] | None:
    """`(job resource URL, job id)` for a job page on Greenhouse's own US hosts, or None.

    The liveness probe asks the resource because the page cannot say a job is closed. The EU hosts
    (`*.eu.greenhouse.io`) and an embedded board (`?gh_jid=` on the employer's site, which does not
    name its board) are None and keep the page probe."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or (parts.hostname or "") not in _HOSTED_HOSTS:
        return None
    match = _HOSTED_JOB_PATH.match(parts.path)
    if match is None:
        return None
    board, job_id = match.groups()
    return f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job_id}", job_id


# Employers' own job pages that name their job (`?gh_jid=`) and not their board, so each is named
# here (T555). The page answers 200 and no job alike for a gone job. Measured 2026-12-26:
# `flatironhealth` answered 4 open ids with their record, and the lead's and a made-up one 404.
_OWN_SITE_BOARDS = {("flatiron.com", "/careers/open-positions/job"): "flatironhealth"}


def own_site_job_api_target(url: str) -> tuple[str, str] | None:
    """`job_api_target` for a job page on an `_OWN_SITE_BOARDS` employer's own site, or None.
    Apart from it because `HOSTED_JOB_URL` mirrors that one."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    board = _OWN_SITE_BOARDS.get((parts.hostname or "", parts.path.rstrip("/")))
    job_id = parse_qs(parts.query).get("gh_jid", [""])[0]
    if board is None or re.fullmatch(r"\d{1,20}", job_id) is None:
        return None
    return f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job_id}", job_id


class GreenhouseProvider:
    name = "greenhouse"
    board_hosts: tuple[str, ...] = ("job-boards.greenhouse.io", "boards.greenhouse.io")

    def board_url(self, slug: str) -> str:
        return (
            f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
            "?content=true&pay_transparency=true"
        )

    def _health_url(self, slug: str) -> str:
        return f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"

    def _posting_url(self, slug: str, provider_posting_id: str) -> str:
        # The single-job endpoint serves the same job object the listing carries, `content`
        # included. `pay_transparency=true` keeps `pay_input_ranges` in `raw_json` exactly as
        # `board_url` does (D25); `questions=false` leaves out the application form.
        return (
            f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{provider_posting_id}"
            "?questions=false&pay_transparency=true"
        )

    def fetch_posting(
        self, fetcher: Fetcher, slug: str, provider_posting_id: str
    ) -> RawPosting | None:
        """One job re-read from its board (`postings refetch`); None when the board 404s it."""
        try:
            result = fetcher.get(self._posting_url(slug, provider_posting_id))
        except FetchFailure as exc:
            if exc.status_code == 404:
                return None
            raise
        job = json.loads(result.content)
        if not isinstance(job, dict):
            raise ValueError("job payload is not an object")
        return parse_job(job)

    def fetch_board(self, fetcher: Fetcher, request: BoardRequest) -> BoardSnapshot:
        try:
            result = fetcher.get(request.url, validators=request.validators)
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
        """The complete decode → BoardSnapshot path (observed_validators is set by the caller).

        Split out of fetch_board, mirroring ashby's method of the same name, so a caller that
        already holds the response bytes can reuse this provider's parsing without a second
        request — the hiring.cafe lane resolves a body-inlined board that way, because it has
        to issue the GET itself to send the identifying UA a provider host is owed.
        """
        try:
            payload = json.loads(content)
            jobs = payload["jobs"]
            if not isinstance(jobs, list):
                raise TypeError("jobs is not a list")
        except (ValueError, RecursionError, KeyError, TypeError) as exc:
            return BoardSnapshot(
                status="failed", postings=[], url=url,
                observed_validators=None, error=f"invalid board payload: {exc}",
            )
        board_total = _meta_total(payload)
        postings: list[RawPosting] = []
        errors: list[str] = []
        for job in jobs:
            try:
                postings.append(parse_job(job))
            except Exception as exc:  # per-posting isolation: positive evidence retained
                job_id = job.get("id", "?") if isinstance(job, dict) else "?"
                errors.append(f"job {job_id}: {exc}")
        if errors and not postings and jobs:
            status, error = "failed", f"all {len(jobs)} jobs failed to parse"
            postings = []
        elif errors:
            status = "partial"
            error = f"{len(errors)} of {len(jobs)} jobs failed to parse: " + "; ".join(errors[:3])
        else:
            status, error = "complete", None
        return BoardSnapshot(
            status=status,
            postings=postings,
            url=url,
            observed_validators=None,
            error=error,
            board_reported_total=board_total,
            board_enumerated=count_listed_ids(jobs, "id"),
            detail_deferred=0,
        )

    def healthcheck(self, fetcher: Fetcher, slug: str) -> BoardHealth:
        from boardwatch.providers.base import health_from_failure

        try:
            result = fetcher.get(self._health_url(slug))
        except FetchFailure as exc:
            return health_from_failure(exc)  # D27: transport → UNREACHABLE, 404 → DEAD, else ERROR
        try:
            jobs = json.loads(result.content)["jobs"]
        except (ValueError, RecursionError, KeyError, TypeError):
            return BoardHealth.ERROR  # 200 body that won't parse is unhealthy, not unreachable
        return BoardHealth.OK if jobs else BoardHealth.EMPTY


def parse_job(job: dict[str, Any]) -> RawPosting:
    if not has_id(job["id"]):
        raise ValueError("no usable id")
    posting_id = str(job["id"])
    title = str(job["title"]).strip()
    if not title:
        raise ValueError("empty title")
    locations: list[str] = []
    location = job.get("location") or {}
    if isinstance(location, dict) and location.get("name"):
        locations.append(str(location["name"]))
    for office in job.get("offices") or []:
        name = office.get("name") if isinstance(office, dict) else None
        if name and str(name) not in locations:
            locations.append(str(name))
    departments = job.get("departments") or []
    department = (
        str(departments[0]["name"])
        if departments and isinstance(departments[0], dict) and departments[0].get("name")
        else None
    )
    content = str(job.get("content") or "")
    body_text = html_to_text(unescape_html_field(content, outer_encoded=True))
    remote_policy: RemotePolicy = (
        "remote" if any("remote" in loc.casefold() for loc in locations) else "unknown"
    )
    return RawPosting(
        provider_posting_id=posting_id,
        title=title,
        url=str(job.get("absolute_url") or ""),
        locations=locations,
        department=department,
        remote_policy=remote_policy,
        posted_at=_parse_dt(job.get("first_published")) or _parse_dt(job.get("created_at")),
        updated_at=_parse_dt(job.get("updated_at")),
        body_text=body_text,
        raw_json=job,
    )


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return to_naive_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None
