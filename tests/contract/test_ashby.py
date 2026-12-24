import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from boardwatch.core.models import BoardRequest, ResponseValidators
from boardwatch.core.politeness import Fetcher
from boardwatch.core.settings import Settings
from boardwatch.providers.ashby import AshbyProvider, parse_job
from boardwatch.providers.base import BoardHealth

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ashby"
BOARD_URL = "https://api.ashbyhq.com/posting-api/job-board/acme?includeCompensation=true"
HOSTED = "https://jobs.ashbyhq.com/api/non-user-graphql"
JOB_1 = "00000000-0000-4000-8000-000000000001"
JOB_2 = "00000000-0000-4000-8000-000000000002"


def _fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _fixture_json(name: str) -> Any:
    return json.loads(_fixture_bytes(name))


def _fetcher(tmp_path: Path, retries: int = 1) -> Fetcher:
    return Fetcher(Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=retries))


def _request(validators: ResponseValidators | None = None) -> BoardRequest:
    return BoardRequest(provider="ashby", slug="acme", url=BOARD_URL, validators=validators)


provider = AshbyProvider()


def test_board_url_includes_compensation_stable_order() -> None:
    assert provider.board_url("acme") == BOARD_URL


@respx.mock
def test_complete_snapshot_uses_html_to_text(tmp_path: Path) -> None:
    respx.get(BOARD_URL).mock(return_value=httpx.Response(200, content=_fixture_bytes("normal.json")))
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    assert snapshot.status == "complete"
    assert snapshot.url == BOARD_URL
    assert len(snapshot.postings) == len(_fixture_json("normal.json")["jobs"])
    for posting in snapshot.postings:
        assert posting.body_text  # via html_to_text(descriptionHtml)
        assert "<" not in posting.body_text  # HTML was stripped


@respx.mock
def test_ashby_states_no_board_total(tmp_path: Path) -> None:
    """The {apiVersion, jobs} envelope carries no count field. None is a CLAIM: the board
    stated nothing.

    Backfilling len(postings) here would make coverage 100% by arithmetic, forever."""
    respx.get(BOARD_URL).mock(return_value=httpx.Response(200, content=_fixture_bytes("normal.json")))
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    assert snapshot.board_reported_total is None
    assert snapshot.board_enumerated == len(snapshot.postings)


@respx.mock
def test_single_range_recognized_interval_maps_salary_scalars(tmp_path: Path) -> None:
    respx.get(BOARD_URL).mock(return_value=httpx.Response(200, content=_fixture_bytes("normal.json")))
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    priced = [p for p in snapshot.postings if p.salary_min is not None]
    assert priced, "fixture contract: >= 1 posting with single-range structured comp"
    for posting in priced:
        assert posting.salary_currency
        assert posting.salary_period in {"year", "month", "week", "day", "hour"}


@respx.mock
def test_one_sided_range_maps_present_side_only(tmp_path: Path) -> None:
    # the attended fixture includes a one-sided (minValue-only) posting
    respx.get(BOARD_URL).mock(return_value=httpx.Response(200, content=_fixture_bytes("normal.json")))
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    one_sided = [p for p in snapshot.postings if p.salary_min is not None and p.salary_max is None]
    assert one_sided, "fixture contract: >= 1 one-sided (minValue-only) posting"
    for posting in one_sided:
        assert posting.salary_currency and posting.salary_period


@respx.mock
def test_multi_tier_fixture_posting_leaves_all_scalars_null(tmp_path: Path) -> None:
    respx.get(BOARD_URL).mock(return_value=httpx.Response(200, content=_fixture_bytes("normal.json")))
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    multi = [
        p
        for p in snapshot.postings
        if len((p.raw_json.get("compensation") or {}).get("compensationTiers") or []) > 1
    ]
    assert multi, "fixture contract: >= 1 multi-tier posting"
    for posting in multi:
        assert posting.salary_min is None and posting.salary_max is None
        assert posting.salary_currency is None and posting.salary_period is None
        assert posting.raw_json.get("compensation") is not None  # raw_json intact


def _comp(*components: dict) -> dict:
    # one tier holding `components` (the live per-tier monetary list; deviation-5 field names ONLY)
    return {"compensationTiers": [{"components": list(components)}]}


def _salary(min_v=180000, max_v=220000, interval="1 YEAR", currency="USD") -> dict:
    return {"compensationType": "Salary", "interval": interval,
            "currencyCode": currency, "minValue": min_v, "maxValue": max_v}


@respx.mock
@pytest.mark.parametrize(
    ("comp", "why"),
    [
        (_comp(_salary(), _salary(min_v=90000, max_v=110000)), "multiple salary ranges"),
        (_comp(_salary(), {"compensationType": "Equity", "interval": "1 YEAR",
                           "currencyCode": "USD", "minValue": 1, "maxValue": 2}),
         "salary plus a non-monetary component"),
        (_comp(_salary(interval="1 QUARTER")), "unrecognized interval"),
        (_comp({"compensationType": "Equity", "interval": "1 YEAR",
                "currencyCode": "USD", "minValue": 1, "maxValue": 2}), "no salary component"),
    ],
)
def test_non_single_range_cases_leave_all_scalars_null(
    tmp_path: Path, comp: dict, why: str
) -> None:
    payload = _fixture_json("normal.json")
    payload["jobs"] = payload["jobs"][:1]
    payload["jobs"][0]["compensation"] = comp
    respx.get(BOARD_URL).mock(return_value=httpx.Response(200, content=json.dumps(payload).encode()))
    posting = provider.fetch_board(_fetcher(tmp_path), _request()).postings[0]
    assert posting.salary_min is None and posting.salary_max is None, why
    assert posting.salary_currency is None and posting.salary_period is None, why
    assert posting.raw_json["compensation"] == comp  # raw_json intact


@respx.mock
def test_max_only_one_sided_maps_present_side(tmp_path: Path) -> None:
    payload = _fixture_json("normal.json")
    payload["jobs"] = payload["jobs"][:1]
    payload["jobs"][0]["compensation"] = _comp(_salary(min_v=None, max_v=200000))
    respx.get(BOARD_URL).mock(return_value=httpx.Response(200, content=json.dumps(payload).encode()))
    posting = provider.fetch_board(_fetcher(tmp_path), _request()).postings[0]
    assert posting.salary_min is None and posting.salary_max == 200000.0
    assert posting.salary_currency == "USD" and posting.salary_period == "year"


@respx.mock
def test_no_compensation_leaves_scalars_null(tmp_path: Path) -> None:
    respx.get(BOARD_URL).mock(return_value=httpx.Response(200, content=_fixture_bytes("normal.json")))
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    # specifically the postings with NO compensation block (fixture has ≥1) — not just "any None"
    no_comp = [p for p in snapshot.postings if not (p.raw_json.get("compensation") or {})]
    assert no_comp, "fixture contract: >= 1 posting without compensation"
    for posting in no_comp:
        assert posting.salary_min is None and posting.salary_max is None
        assert posting.salary_currency is None and posting.salary_period is None


@pytest.mark.parametrize(
    ("job", "expected"),
    [
        ({"workplaceType": "Hybrid", "isRemote": True}, "hybrid"),
        ({"workplaceType": "Remote", "isRemote": True}, "remote"),
        ({"workplaceType": "OnSite", "isRemote": False}, "onsite"),
        ({"isRemote": True}, "remote"),
        ({"workplaceType": "Contract", "isRemote": True}, "remote"),
    ],
    ids=[
        "hybrid-is-remote-true",
        "remote-is-remote-true",
        "onsite-is-remote-false",
        "workplace-type-absent",
        "workplace-type-unknown",
    ],
)
def test_workplace_type_is_read_before_is_remote(
    job: dict[str, Any], expected: str
) -> None:
    posting = parse_job({
        "id": "00000000-0000-4000-8000-000000000009",
        "title": "Engineer",
        "jobUrl": "https://jobs.ashbyhq.com/acme/00000000-0000-4000-8000-000000000009",
        "location": "Austin, TX",
        **job,
    })
    assert posting.remote_policy == expected


@respx.mock
def test_empty_board_is_complete_empty(tmp_path: Path) -> None:
    respx.get(BOARD_URL).mock(return_value=httpx.Response(200, content=_fixture_bytes("empty.json")))
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    assert snapshot.status == "complete"
    assert snapshot.postings == []


@respx.mock
def test_per_job_parse_error_produces_partial(tmp_path: Path) -> None:
    payload = _fixture_json("normal.json")
    del payload["jobs"][0]["title"]
    respx.get(BOARD_URL).mock(return_value=httpx.Response(200, json=payload))
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    assert snapshot.status == "partial"
    assert len(snapshot.postings) == len(payload["jobs"]) - 1


@respx.mock
def test_dead_maps_to_failed(tmp_path: Path) -> None:
    respx.get(BOARD_URL).mock(return_value=httpx.Response(404, content=_fixture_bytes("dead.json")))
    respx.post(url__startswith=HOSTED).mock(
        return_value=httpx.Response(200, content=_fixture_bytes("hosted_absent.json"))
    )
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    assert snapshot.status == "failed"
    assert snapshot.postings == []
    assert snapshot.dead is True


@respx.mock
def test_304_maps_to_unchanged(tmp_path: Path) -> None:
    headers = _fixture_json("normal_response_headers.json")
    route = respx.get(BOARD_URL).mock(return_value=httpx.Response(304))
    snapshot = provider.fetch_board(
        _fetcher(tmp_path),
        _request(ResponseValidators(etag=headers["etag"], last_modified=headers["last_modified"])),
    )
    assert route.calls[0].request.headers["If-None-Match"] == headers["etag"]
    assert snapshot.status == "unchanged"
    assert snapshot.postings == []


@respx.mock
@pytest.mark.parametrize(
    ("fixture", "status_code", "expected"),
    [
        ("normal.json", 200, BoardHealth.OK),
        ("empty.json", 200, BoardHealth.EMPTY),
        (None, 500, BoardHealth.ERROR),
    ],
)
def test_healthcheck_mapping(
    tmp_path: Path, fixture: str | None, status_code: int, expected: BoardHealth
) -> None:
    content = _fixture_bytes(fixture) if fixture else b""
    respx.get(BOARD_URL).mock(return_value=httpx.Response(status_code, content=content))
    assert provider.healthcheck(_fetcher(tmp_path), "acme") == expected


@respx.mock
def test_healthcheck_transport_failure_is_unreachable(tmp_path: Path) -> None:
    respx.get(BOARD_URL).mock(side_effect=httpx.ConnectError("boom"))
    assert provider.healthcheck(_fetcher(tmp_path), "acme") == BoardHealth.UNREACHABLE


# ---- T455: the posting API is off (404) and the hosted page serves the board


def _hosted(
    board: httpx.Response | Exception, jobs: dict[str, httpx.Response] | None = None
) -> respx.Route:
    """The posting API answers 404; the hosted page answers `board`, then `jobs` by id."""
    respx.get(BOARD_URL).mock(return_value=httpx.Response(404, content=_fixture_bytes("dead.json")))

    def answer(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content)
        assert sent["variables"]["organizationHostedJobsPageName"] == "acme"
        if sent["operationName"] == "ApiJobBoardWithTeams":
            if isinstance(board, Exception):
                raise board
            return board
        assert jobs is not None
        # The fixture holds what the live query returned, so every field in it must be asked for.
        for field in _fixture_json("hosted_job.json")["data"]["jobPosting"]:
            assert f" {field} " in sent["query"]
        return jobs[sent["variables"]["jobPostingId"]]

    return respx.post(url__startswith=HOSTED).mock(side_effect=answer)


def _hosted_job(job_id: str, **fields: Any) -> httpx.Response:
    payload = _fixture_json("hosted_job.json")
    payload["data"]["jobPosting"] |= {"id": job_id, **fields}
    return httpx.Response(200, json=payload)


def _hosted_board() -> httpx.Response:
    return httpx.Response(200, content=_fixture_bytes("hosted_board.json"))


GONE_JOB = httpx.Response(200, json={"data": {"jobPosting": None}})


@respx.mock
@pytest.mark.usefixtures("no_real_sleep")
def test_a_board_whose_api_is_off_is_read_from_its_hosted_page(tmp_path: Path) -> None:
    _hosted(_hosted_board(), {
        JOB_1: _hosted_job(JOB_1), JOB_2: _hosted_job(JOB_2, workplaceType="Remote"),
    })
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    assert (snapshot.status, snapshot.dead, snapshot.error) == ("complete", False, None)
    assert snapshot.listed_ids == {JOB_1, JOB_2}
    assert snapshot.board_enumerated == 2 and snapshot.detail_deferred == 0
    first, second = snapshot.postings
    assert first.provider_posting_id == JOB_1
    assert first.title == "Software Engineer, New Grad"
    assert first.url == f"https://jobs.ashbyhq.com/acme/{JOB_1}"
    assert first.locations == ["New York, NY", "Seattle, WA"]
    assert first.department == "Engineering"
    assert first.posted_at == datetime(2026, 12, 1)
    assert "build the Acme widget platform & its services." in first.body_text
    assert first.raw_json["employmentType"] == "FullTime"  # the review gate reads it
    assert (first.remote_policy, second.remote_policy) == ("hybrid", "remote")
    assert first.salary_min is None


@respx.mock
@pytest.mark.usefixtures("no_real_sleep")
def test_a_job_already_stored_is_listed_and_not_read_again(tmp_path: Path) -> None:
    route = _hosted(_hosted_board(), {JOB_2: _hosted_job(JOB_2)})
    request = _request().model_copy(update={"known_posting_ids": frozenset({JOB_1})})
    snapshot = provider.fetch_board(_fetcher(tmp_path), request)
    assert snapshot.status == "complete"
    assert [p.provider_posting_id for p in snapshot.postings] == [JOB_2]
    assert snapshot.listed_ids == {JOB_1, JOB_2}  # else the apply would close JOB_1
    assert route.call_count == 2
    assert provider.reads_known_ids is True  # the scan passes the ids only to such a provider


@respx.mock
@pytest.mark.usefixtures("no_real_sleep")
@pytest.mark.parametrize("answer", [
    httpx.Response(404),
    httpx.Response(429),
    httpx.Response(500),
    httpx.ConnectError("boom"),
    httpx.Response(200, content=b"<html>"),
    httpx.Response(200, json={"data": {}}),
    httpx.Response(200, json={"data": None}),
    httpx.Response(200, json={"errors": [{"message": "x"}], "data": {"jobBoard": None}}),
    httpx.Response(200, json={"data": {"jobBoard": {"jobPostings": None}}}),
    httpx.Response(200, json={"data": {"jobBoard": {"jobPostings": [{"id": None}]}}}),
    httpx.Response(200, json={"data": {"jobBoard": {"jobPostings": [{"id": JOB_1}, {"id": {}}]}}}),
])
def test_an_unreadable_hosted_page_is_a_failed_scan_and_never_dead(
    tmp_path: Path, answer: httpx.Response | Exception
) -> None:
    _hosted(answer)
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    assert (snapshot.status, snapshot.dead) == ("failed", False)
    assert snapshot.postings == [] and snapshot.listed_ids == frozenset()
    assert provider.healthcheck(_fetcher(tmp_path), "acme") not in (
        BoardHealth.DEAD, BoardHealth.OK, BoardHealth.EMPTY,
    )


@respx.mock
@pytest.mark.usefixtures("no_real_sleep")
@pytest.mark.parametrize("status_code", [403, 429, 500])
def test_only_a_404_leads_to_the_hosted_page(tmp_path: Path, status_code: int) -> None:
    route = _hosted(_hosted_board())
    respx.get(BOARD_URL).mock(return_value=httpx.Response(status_code))
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    assert (snapshot.status, snapshot.dead) == ("failed", False)
    assert not route.called


@respx.mock
@pytest.mark.usefixtures("no_real_sleep")
@pytest.mark.parametrize("bad", [
    httpx.Response(500),
    httpx.Response(200, json={"errors": [{"message": "x"}], "data": {"jobPosting": None}}),
    _hosted_job(JOB_1),  # another job than the one asked for
])
def test_one_unreadable_job_leaves_the_board_partial_and_still_listed(
    tmp_path: Path, bad: httpx.Response
) -> None:
    _hosted(_hosted_board(), {JOB_1: _hosted_job(JOB_1), JOB_2: bad})
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    assert snapshot.status == "partial" and JOB_2 in (snapshot.error or "")
    assert [p.provider_posting_id for p in snapshot.postings] == [JOB_1]
    assert snapshot.listed_ids == {JOB_1, JOB_2}


@respx.mock
@pytest.mark.usefixtures("no_real_sleep")
def test_every_job_unreadable_is_a_failed_scan(tmp_path: Path) -> None:
    _hosted(_hosted_board(), {JOB_1: httpx.Response(500), JOB_2: httpx.Response(500)})
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    assert (snapshot.status, snapshot.dead, snapshot.postings) == ("failed", False, [])


@respx.mock
@pytest.mark.usefixtures("no_real_sleep")
def test_a_job_gone_between_the_list_and_its_read_is_not_listed(tmp_path: Path) -> None:
    _hosted(_hosted_board(), {JOB_1: _hosted_job(JOB_1), JOB_2: GONE_JOB})
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    assert snapshot.status == "complete" and snapshot.listed_ids == {JOB_1}


@respx.mock
@pytest.mark.usefixtures("no_real_sleep")
def test_the_detail_budget_bounds_the_hosted_reads(tmp_path: Path) -> None:
    route = _hosted(_hosted_board(), {JOB_1: _hosted_job(JOB_1)})
    request = _request().model_copy(update={"detail_budget": 1})
    snapshot = provider.fetch_board(_fetcher(tmp_path), request)
    assert (snapshot.status, snapshot.detail_deferred, len(snapshot.postings)) == ("partial", 1, 1)
    assert route.call_count == 2 and snapshot.listed_ids == {JOB_1, JOB_2}


@respx.mock
@pytest.mark.usefixtures("no_real_sleep")
@pytest.mark.parametrize(("board", "expected"), [
    (_hosted_board(), BoardHealth.OK),
    (httpx.Response(200, json={"data": {"jobBoard": {"jobPostings": []}}}), BoardHealth.EMPTY),
    (httpx.Response(200, content=_fixture_bytes("hosted_absent.json")), BoardHealth.DEAD),
])
def test_health_of_a_board_whose_api_is_off(
    tmp_path: Path, board: httpx.Response, expected: BoardHealth
) -> None:
    _hosted(board)
    assert provider.healthcheck(_fetcher(tmp_path), "acme") == expected


@respx.mock
@pytest.mark.usefixtures("no_real_sleep")
def test_one_job_is_re_read_from_the_hosted_page(tmp_path: Path) -> None:
    _hosted(_hosted_board(), {JOB_1: _hosted_job(JOB_1), JOB_2: GONE_JOB})
    fetcher = _fetcher(tmp_path)
    scanned = provider.fetch_board(fetcher, _request()).postings[0]
    assert provider.fetch_posting(fetcher, "acme", JOB_1) == scanned
    assert provider.fetch_posting(fetcher, "acme", JOB_2) is None


def test_huge_board_parses_under_memory_ceiling(capsys: pytest.CaptureFixture[str]) -> None:
    """D26: the 1.7 MB worst case parses in a SUBPROCESS with peak tracemalloc ≤ 64 MiB
    over the COMPLETE provider path — fetch_board(fetcher) → BoardSnapshot, not just
    json.loads. The probe goes through fetch_board with a fixture-backed Fetcher; the
    parent emits the report so the measured peak is always logged, even on success."""
    result = subprocess.run(
        [sys.executable, "-m", "tests.contract._ashby_huge_probe", str(FIXTURES / "huge.json")],
        capture_output=True,
        text=True,
        check=True,
    )
    report = json.loads(result.stdout)
    with capsys.disabled():  # pytest captures stdout by default; surface the peak on success too
        print(f"ashby huge-board D26 measurement: {report}")
    assert report["status"] == "complete"
    assert report["postings"] >= 100
    assert report["peak_bytes"] <= 64 * 1024 * 1024, report


@respx.mock
def test_board_enumerated_counts_listed_ids_not_surviving_postings(tmp_path: Path) -> None:
    """`board_enumerated` means the same thing on every provider: DISTINCT POSTING IDS LISTED,
    before the detail budget and before parse failures drop anything (core/models.py).
    Counting survivors made this a parse-failure count on the single-request providers and a
    listing census on the paged ones — one persisted column, two meanings."""
    payload = {"jobs": [
        {"id": "a", "title": "Engineer A", "jobUrl": "https://jobs.ashbyhq.com/acme/a",
         "descriptionHtml": "<p>body</p>", "location": "Remote"},
        {"id": "b", "jobUrl": "https://jobs.ashbyhq.com/acme/b",
         "descriptionHtml": "<p>body</p>", "location": "Remote"},
        {"title": "No id", "jobUrl": "https://jobs.ashbyhq.com/acme/c",
         "descriptionHtml": "<p>body</p>", "location": "Remote"},
    ]}
    respx.get(BOARD_URL).mock(return_value=httpx.Response(200, json=payload))
    snapshot = provider.fetch_board(_fetcher(tmp_path), _request())
    assert snapshot.board_enumerated == 2  # "a" and "b"; the id-less row cannot be keyed
    assert len(snapshot.postings) == 1  # "b" has no title
    assert snapshot.board_reported_total is None
