"""Ashby provider (§3.3, Appendix A). The only v1 writer of salary_* scalars
(D19/D25: structured provider fields only, display-only).

api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true returns
{"jobs": [...]} with descriptionHtml (→ html_to_text, the Greenhouse path) and
structured compensation. Responses reach Ramp-scale 1.7 MB; D26 permits an
ordinary single-pass parse, gated by a subprocess tracemalloc ≤ 64 MiB ceiling.

Compensation contract (round 1 finding 5): salary_* scalars are written iff a
posting carries exactly ONE compensation range in a single currency with a
recognized interval; the interval normalizes to {year|month|week|day|hour};
a one-sided range maps the present side; multiple ranges/tiers, non-monetary
components, or unrecognized intervals leave ALL scalars NULL, raw_json intact.

An employer can turn the posting API off and keep its hosted page: the API then answers 404 for a
board with open jobs (Whatnot and EvenUp, 125 and 43 jobs, 2026-12-22). Only on that 404 the board
is asked through the hosted page's own query (T455): one request for the ids, then one per job not
stored yet, whose body is then never refreshed. That endpoint is undocumented, so only its explicit
"no such board" (`jobBoard: null`) is `dead`; every other failure there is a plain failed scan.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from boardwatch.core.clock import to_naive_utc
from boardwatch.core.html_text import html_to_text, unescape_html_field
from boardwatch.core.models import BoardRequest, BoardSnapshot, RawPosting, RemotePolicy
from boardwatch.core.politeness import Fetcher, FetchFailure
from boardwatch.providers.base import (
    BoardHealth,
    count_listed_ids,
    detail_phase_stops,
    has_id,
    health_from_failure,
)

_INTERVALS = {
    "1 YEAR": "year",
    "1 MONTH": "month",
    "1 WEEK": "week",
    "1 DAY": "day",
    "1 HOUR": "hour",
}

# `workplaceType` is Ashby's structured signal; `isRemote` is true on Hybrid jobs too, so it
# is only a fallback when `workplaceType` is absent or outside this closed catalog.
_WORKPLACE_POLICY: dict[str, RemotePolicy] = {
    "Remote": "remote",
    "Hybrid": "hybrid",
    "OnSite": "onsite",
}


_JOB_PATH = re.compile(
    r"/([^/]+)/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?:/application)?/?", re.IGNORECASE
)


_HOSTED_API = "https://jobs.ashbyhq.com/api/non-user-graphql?op="
_HOSTED_BOARD_QUERY = (
    "query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) {"
    " jobBoard: jobBoardWithTeams("
    "organizationHostedJobsPageName: $organizationHostedJobsPageName) { jobPostings { id } } }"
)
_HOSTED_JOB_QUERY = (
    "query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) {"
    " jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName,"
    " jobPostingId: $jobPostingId) { id title departmentName locationName secondaryLocationNames"
    " workplaceType employmentType publishedDate compensationTierSummary descriptionHtml } }"
)


def _ask_hosted(
    fetcher: Fetcher, operation: str, query: str, field: str, variables: dict[str, str]
) -> dict[str, Any] | None:
    """`data.<field>` of one hosted-page query; None only when the answer says it is null.

    Raises `FetchFailure` for a failed request and `ValueError` for any other answer, a GraphQL
    error included, so that "there is none" is never read from an answer that did not say it.
    """
    body = {"operationName": operation, "variables": variables, "query": query}
    answer = json.loads(fetcher.post_json(_HOSTED_API + operation, body).content)
    data = answer.get("data") if isinstance(answer, dict) and not answer.get("errors") else None
    if not isinstance(data, dict) or field not in data:
        raise ValueError(f"hosted page answered {operation} without data")
    found = data[field]
    if found is not None and not isinstance(found, dict):
        raise ValueError(f"hosted page {field} is not an object")
    return found


def _hosted_ids(fetcher: Fetcher, slug: str) -> list[str] | None:
    """The job ids the hosted page lists, or None when it says there is no such board."""
    board = _ask_hosted(
        fetcher, "ApiJobBoardWithTeams", _HOSTED_BOARD_QUERY, "jobBoard",
        {"organizationHostedJobsPageName": slug},
    )
    if board is None:
        return None
    rows = board.get("jobPostings")
    if not isinstance(rows, list) or not all(
        isinstance(row, dict) and isinstance(row.get("id"), str) and has_id(row["id"])
        for row in rows
    ):
        raise ValueError("hosted page jobPostings is not a list of jobs with ids")
    return list(dict.fromkeys(row["id"] for row in rows))


def _hosted_job(fetcher: Fetcher, slug: str, job_id: str) -> RawPosting | None:
    """One job from the hosted page, or None when it says the job is not there.

    Rebuilt as the posting API's own job object, so `parse_job` and every reader of an Ashby
    `raw_json` see one shape. The hosted page states pay as display text only: no salary scalars.
    """
    job = _ask_hosted(
        fetcher, "ApiJobPosting", _HOSTED_JOB_QUERY, "jobPosting",
        {"organizationHostedJobsPageName": slug, "jobPostingId": job_id},
    )
    if job is None:
        return None
    if str(job.get("id")) != job_id:
        raise ValueError("hosted page answered with another job")
    return parse_job({
        "id": job_id,
        "title": job["title"],
        "department": job.get("departmentName"),
        "employmentType": job.get("employmentType"),
        "location": job.get("locationName"),
        "secondaryLocations": [
            {"location": name} for name in job.get("secondaryLocationNames") or []
        ],
        "publishedAt": job.get("publishedDate"),
        "isRemote": job.get("workplaceType") == "Remote",
        "workplaceType": job.get("workplaceType"),
        "jobUrl": f"https://jobs.ashbyhq.com/{slug}/{job_id}",
        "descriptionHtml": job.get("descriptionHtml"),
        "compensation": {"compensationTierSummary": job.get("compensationTierSummary")},
    })


def embedded_job_url(url: str) -> tuple[str, str] | None:
    """`(the job as Ashby's embed serves it, job id)` for a hosted job page, or None.

    An employer that shows its jobs on its own careers site turns the hosted pages off, and then
    every one of them answers 404, open jobs included. The embed that careers site loads keeps
    answering: 200 with the job when it is posted, 404 when it is not (measured 2026-12-15).
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    match = _JOB_PATH.fullmatch(parts.path)
    if parts.scheme not in ("http", "https") or parts.hostname != "jobs.ashbyhq.com" or not match:
        return None
    org, job_id = match[1], match[2].lower()
    return f"https://jobs.ashbyhq.com/{org}/{job_id}?embed=js", job_id


def embedded_ad_html(content: bytes, job_id: str) -> str:
    """The ad's HTML in the embedded job page `embedded_job_url` names (T466)."""
    page = content.decode("utf-8", "replace")
    start = page.index(f'{{"id":"{job_id}"', page.index('"posting":'))
    posting, _ = json.JSONDecoder().raw_decode(page, start)
    return str(posting["descriptionHtml"] or "")


class AshbyProvider:
    name = "ashby"
    # Only the hosted-page path reads them: it skips the detail read for a job already stored.
    reads_known_ids = True
    board_hosts: tuple[str, ...] = ("jobs.ashbyhq.com",)

    def board_url(self, slug: str) -> str:
        return f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"

    def fetch_board(self, fetcher: Fetcher, request: BoardRequest) -> BoardSnapshot:
        try:
            result = fetcher.get(request.url, validators=request.validators)
        except FetchFailure as exc:
            if exc.status_code == 404:
                return self._fetch_hosted_board(fetcher, request, str(exc))
            return _failed(request.url, str(exc))
        if result.not_modified:
            return BoardSnapshot(
                status="unchanged", postings=[], url=request.url,
                observed_validators=None, error=None,
            )
        snapshot = self.parse_payload(result.content, url=request.url)
        return snapshot.model_copy(update={"observed_validators": result.observed_validators})

    def _fetch_hosted_board(
        self, fetcher: Fetcher, request: BoardRequest, api_error: str
    ) -> BoardSnapshot:
        """The board through its hosted page, once the posting API has answered 404 (T455)."""
        try:
            ids = _hosted_ids(fetcher, request.slug)
        except (FetchFailure, ValueError, RecursionError) as exc:
            return _failed(request.url, f"{api_error}; hosted page: {exc}")
        if ids is None:
            return _failed(request.url, api_error, dead=True)
        new = [job_id for job_id in ids if job_id not in request.known_posting_ids]
        unseen = new[: request.detail_budget]
        errors: list[str] = []
        if len(new) > len(unseen):
            errors.append(
                f"detail budget of {request.detail_budget} exceeded ({len(new)} unseen postings); "
                "raise detail_fetch_budget or rescan"
            )
        postings: list[RawPosting] = []
        gone: set[str] = set()
        failures: list[str] = []
        for index, job_id in enumerate(unseen):
            if detail_phase_stops(
                fetcher, kept=bool(postings), left=len(unseen) - index, errors=errors
            ):
                unseen = unseen[:index]
                break
            try:
                posting = _hosted_job(fetcher, request.slug, job_id)
            except Exception as exc:  # per-posting isolation
                failures.append(f"job {job_id}: {exc}")
                continue
            if posting is None:
                gone.add(job_id)
            else:
                postings.append(posting)
        errors += failures
        if failures and len(failures) == len(unseen):
            return _failed(
                request.url, f"all {len(unseen)} hosted jobs failed; {failures[0]}"
            ).model_copy(update={
                "board_enumerated": len(ids), "detail_deferred": len(new) - len(unseen),
            })
        return BoardSnapshot(
            status="partial" if errors else "complete",
            postings=postings, url=request.url, observed_validators=None,
            error=f"{len(errors)} issue(s): " + "; ".join(errors[:3]) if errors else None,
            listed_ids=frozenset(ids) - gone,
            board_reported_total=None,
            board_enumerated=len(ids),
            detail_deferred=len(new) - len(unseen),
        )

    def parse_payload(self, content: bytes, *, url: str) -> BoardSnapshot:
        """The complete decode → BoardSnapshot path (shared by fetch_board and the
        D26 huge-board subprocess probe; observed_validators is set by the caller)."""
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
        postings: list[RawPosting] = []
        errors: list[str] = []
        for job in jobs:
            try:
                postings.append(parse_job(job))
            except Exception as exc:  # per-posting isolation
                job_id = job.get("id", "?") if isinstance(job, dict) else "?"
                errors.append(f"job {job_id}: {exc}")
        if errors and not postings and jobs:
            status, error = "failed", f"all {len(jobs)} jobs failed to parse"
        elif errors:
            status = "partial"
            error = f"{len(errors)} of {len(jobs)} jobs failed to parse: " + "; ".join(errors[:3])
        else:
            status, error = "complete", None
        return BoardSnapshot(
            status=status,
            postings=postings, url=url, observed_validators=None, error=error,
            # This API states no total. None, deliberately — see D-271 and D-028.
            board_reported_total=None,
            board_enumerated=count_listed_ids(jobs, "id"),
            detail_deferred=0,
        )

    def fetch_posting(
        self, fetcher: Fetcher, slug: str, provider_posting_id: str
    ) -> RawPosting | None:
        """One job re-read from its board (`postings refetch`): the WHOLE listing, filtered to
        the id, because the posting API has no per-job read. A board whose API answers 404 is
        asked through its hosted page. None when neither serves the id."""
        try:
            result = fetcher.get(self.board_url(slug))
        except FetchFailure as exc:
            if exc.status_code == 404:
                return _hosted_job(fetcher, slug, provider_posting_id)
            raise
        payload = json.loads(result.content)
        jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(jobs, list):
            raise ValueError("invalid board payload: missing 'jobs' list")
        for job in jobs:
            if isinstance(job, dict) and str(job.get("id")) == provider_posting_id:
                return parse_job(job)
        return None

    def healthcheck(self, fetcher: Fetcher, slug: str) -> BoardHealth:
        try:
            result = fetcher.get(self.board_url(slug))
        except FetchFailure as exc:
            if exc.status_code == 404:
                return _hosted_health(fetcher, slug)
            return health_from_failure(exc)
        try:
            jobs = json.loads(result.content)["jobs"]
        except (ValueError, RecursionError, KeyError, TypeError):
            return BoardHealth.ERROR
        return BoardHealth.OK if jobs else BoardHealth.EMPTY


def _failed(url: str, error: str, *, dead: bool = False) -> BoardSnapshot:
    return BoardSnapshot(
        status="failed", postings=[], url=url, observed_validators=None, error=error, dead=dead,
    )


def _hosted_health(fetcher: Fetcher, slug: str) -> BoardHealth:
    try:
        ids = _hosted_ids(fetcher, slug)
    except FetchFailure as exc:
        # A 404 here is the undocumented endpoint gone, not this board: never DEAD.
        return health_from_failure(exc, dead_status=-1)
    except (ValueError, RecursionError):
        return BoardHealth.ERROR
    if ids is None:
        return BoardHealth.DEAD
    return BoardHealth.OK if ids else BoardHealth.EMPTY


def parse_job(job: dict[str, Any]) -> RawPosting:
    if not has_id(job["id"]):
        raise ValueError("no usable id")
    posting_id = str(job["id"])
    title = str(job["title"]).strip()
    if not title:
        raise ValueError("empty title")
    locations: list[str] = []
    if job.get("location"):
        locations.append(str(job["location"]))
    for sec in job.get("secondaryLocations") or []:
        name = sec.get("location") if isinstance(sec, dict) else None
        if name and str(name) not in locations:
            locations.append(str(name))
    department = str(job["department"]) if job.get("department") else None
    body_text = html_to_text(unescape_html_field(str(job.get("descriptionHtml") or "")))
    is_remote = job.get("isRemote") is True  # structured boolean, not text mining (deviation 4)
    workplace = job.get("workplaceType")
    policy = _WORKPLACE_POLICY.get(workplace) if isinstance(workplace, str) else None
    if policy is not None:
        remote_policy: RemotePolicy = policy
    else:
        remote_policy = (
            "remote"
            if is_remote or any("remote" in loc.casefold() for loc in locations)
            else "unknown"
        )
    salary = _map_compensation(job.get("compensation"))
    return RawPosting(
        provider_posting_id=posting_id,
        title=title,
        url=str(job.get("jobUrl") or ""),
        locations=locations,
        department=department,
        remote_policy=remote_policy,
        posted_at=_parse_dt(job.get("publishedAt")),
        updated_at=None,
        body_text=body_text,
        raw_json=job,
        **salary,
    )


def _map_compensation(comp: Any) -> dict[str, Any]:
    # Contract: scalars written IFF the posting carries EXACTLY ONE compensation range
    # in a single currency with a recognized interval. Field names are deviation-5-pinned
    # (compensationTiers[].components[].{compensationType, interval, currencyCode,
    # minValue, maxValue}) — no unpinned aliases. A salary range accompanied by ANY other
    # component (equity, bonus, …) is NOT "exactly one range" → all scalars NULL.
    null = {"salary_min": None, "salary_max": None, "salary_currency": None, "salary_period": None}
    if not isinstance(comp, dict):
        return null
    tiers = comp.get("compensationTiers") or []
    if len(tiers) != 1 or not isinstance(tiers[0], dict):
        return null  # multiple tiers (or none) → NULL
    components = tiers[0].get("components") or []
    if len(components) != 1 or not isinstance(components[0], dict):
        return null  # zero, or salary-plus-non-monetary, or multiple ranges → NULL
    component = components[0]
    if str(component.get("compensationType", "")).lower() != "salary":
        return null  # the sole component is non-monetary → NULL
    period = _INTERVALS.get(str(component.get("interval", "")).upper())
    currency = component.get("currencyCode")
    if period is None or not currency:
        return null  # unrecognized interval or missing currency → NULL
    min_value = component.get("minValue")
    max_value = component.get("maxValue")
    if min_value is None and max_value is None:
        return null
    return {
        "salary_min": float(min_value) if min_value is not None else None,
        "salary_max": float(max_value) if max_value is not None else None,
        "salary_currency": str(currency),
        "salary_period": period,
    }


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return to_naive_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None
