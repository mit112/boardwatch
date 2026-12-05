"""T343: each board scan records what its own requests cost — requests, seconds inside the send,
and details started — so a scan change can be measured per board, not only per provider or host.

The acceptance has two halves: on a planted run the per-board requests sum to the `Fetcher`'s own
count (read here through the transport too, a different path from the meter), and a board queued
behind a sibling on its host shows that wait outside its request seconds.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import httpx
import pytest
from sqlalchemy import Engine, insert, select

from boardwatch.core.models import BoardRequest, BoardSnapshot
from boardwatch.core.politeness import Fetcher, FetchFailure, HostPacing
from boardwatch.core.settings import Settings
from boardwatch.providers.base import BoardHealth, detail_phase_stops
from boardwatch.scan.coordinator import run_scan
from boardwatch.scan.workers import board_deadline_snapshot, fetch_board_job
from boardwatch.store import tables
from tests.conftest import hold_on_fetcher_clock

#: Per board: how many details its listing names. The detail answering 500 still costs a request.
#: `delta` answers 304: no details, and its one request must still be stored.
DETAILS = {"alpha": 3, "beta": 0, "gamma": 2, "delta": 0}
FAILING_DETAIL = "https://gamma.cost.example/detail/1"


class _CostProvider:
    """One listing GET, then a detail loop through the shared stop, as SmartRecruiters does."""

    name = "greenhouse"
    board_hosts: tuple[str, ...] = ()

    def board_url(self, slug: str) -> str:
        return f"https://{slug}.cost.example/list"

    def fetch_board(self, fetcher: Fetcher, request: BoardRequest) -> BoardSnapshot:
        fetcher.get(request.url)
        if request.slug == "delta":
            return BoardSnapshot(status="unchanged", postings=[], url=request.url,
                                 observed_validators=None)
        errors: list[str] = []
        details = DETAILS[request.slug]
        for index in range(details):
            if detail_phase_stops(fetcher, kept=False, left=details - index, errors=errors):
                break
            try:
                fetcher.get(f"https://{request.slug}.cost.example/detail/{index}")
            except FetchFailure as exc:
                errors.append(str(exc))
        return BoardSnapshot(
            status="partial" if errors else "complete", postings=[], url=request.url,
            observed_validators=None, error="; ".join(errors) or None,
        )

    def healthcheck(self, fetcher: Fetcher, slug: str) -> BoardHealth:
        return BoardHealth.OK


def _settings(tmp_path: Path, **overrides: float) -> Settings:
    fields: dict[str, float] = {"retry_attempts": 1, "per_host_delay_seconds": 0.25, **overrides}
    return Settings(data_dir=tmp_path, config_dir=tmp_path, **fields)


@pytest.mark.usefixtures("no_real_sleep")
def test_per_board_requests_sum_to_the_fetchers_own_count_and_are_stored(
    engine: Engine, tmp_path: Path
) -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(500 if str(request.url) == FAILING_DETAIL else 200, content=b"{}")

    with engine.begin() as conn:
        for slug in DETAILS:
            conn.execute(insert(tables.companies).values(
                name=slug, provider="greenhouse", slug=slug, source="user", watched=True,
            ))
    settings = _settings(tmp_path, scan_workers=2)
    fetcher = Fetcher(
        settings, client=httpx.Client(transport=httpx.MockTransport(handler)), pacing=HostPacing()
    )
    run_scan(engine, settings, providers={"greenhouse": _CostProvider()}, fetcher=fetcher)

    with engine.connect() as conn:
        rows = {
            r.slug: r for r in conn.execute(
                select(tables.companies.c.slug, tables.board_scans.c.status,
                       tables.board_scans.c.fetch_requests,
                       tables.board_scans.c.request_seconds, tables.board_scans.c.detail_fetches)
                .join(tables.companies, tables.companies.c.id == tables.board_scans.c.company_id)
            )
        }
    # one listing plus each detail, the failed one included; from the plan above, not the meter
    assert {s: (r.fetch_requests, r.detail_fetches) for s, r in rows.items()} == {
        s: (1 + n, n) for s, n in DETAILS.items()
    }
    assert rows["delta"].status == "unchanged"
    assert sum(r.fetch_requests for r in rows.values()) == len(sent) == sum(
        c.requests for c in fetcher.host_costs().values()
    )
    assert all(r.request_seconds is not None and r.request_seconds >= 0 for r in rows.values())


_SLOW = 0.3
#: This test's per-host pacing, wider than the default so a clock that counted it reads far past
#: the bound below, whatever the thread handoff after the first send's stamp costs.
_PACE = 0.5


def test_a_board_queued_behind_a_sibling_shows_the_wait_outside_its_request_seconds(
    tmp_path: Path, fetcher_clock: str
) -> None:
    """Real time: the subject is the wait. Both boards ask one host; the second queues for the
    first's send and then paces, and neither is its own request time."""
    sending = threading.Event()

    def slow(_request: httpx.Request) -> httpx.Response:
        sending.set()
        hold_on_fetcher_clock(_SLOW)
        return httpx.Response(200, content=b"{}")

    class _OneGet(_CostProvider):
        def board_url(self, slug: str) -> str:
            return f"https://shared.cost.example/{slug}"

        def fetch_board(self, fetcher: Fetcher, request: BoardRequest) -> BoardSnapshot:
            fetcher.get(request.url)
            return BoardSnapshot(status="complete", postings=[], url=request.url,
                                 observed_validators=None)

    settings = _settings(tmp_path, per_host_delay_seconds=_PACE)
    fetcher = Fetcher(
        settings, client=httpx.Client(transport=httpx.MockTransport(slow)), pacing=HostPacing()
    )
    provider = _OneGet()
    snapshots: dict[str, BoardSnapshot] = {}

    def run(slug: str) -> None:
        request = BoardRequest(provider="greenhouse", slug=slug, url=provider.board_url(slug))
        snapshots[slug] = fetch_board_job(provider, fetcher, request, time.monotonic() + 30, 30)

    first = threading.Thread(target=run, args=("first",))
    second = threading.Thread(target=run, args=("second",))
    first.start()
    assert sending.wait(5)  # the first holds the host's lock, so the second queues behind it
    second.start()
    first.join()
    second.join()

    queued = snapshots["second"]
    assert queued.fetch_requests == 1
    assert queued.request_seconds is not None and queued.fetch_seconds is not None
    # its own send only: the lock wait (most of _SLOW) and the pacing are outside it. A busy
    # runner's overhead gets 0.25 s; a clock that counted the pacing reads about _SLOW + _PACE.
    # The handler holds on the fetcher's own clock, so the floor is exact at any tick (T410).
    assert _SLOW <= queued.request_seconds < _SLOW + 0.25, queued
    assert queued.fetch_seconds - queued.request_seconds >= _PACE, queued


def test_a_board_its_clock_cuts_keeps_the_requests_it_made(tmp_path: Path) -> None:
    class _Overruns(_CostProvider):
        def fetch_board(self, fetcher: Fetcher, request: BoardRequest) -> BoardSnapshot:
            fetcher.get(request.url)
            time.sleep(0.15)  # past the board's 0.1 s: the next request is refused unsent
            try:
                fetcher.get(request.url)
            except FetchFailure as exc:
                return BoardSnapshot(status="failed", postings=[], url=request.url,
                                     observed_validators=None, error=str(exc))
            raise AssertionError("the board's clock did not refuse the second request")

    fetcher = Fetcher(
        _settings(tmp_path),
        client=httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))),
        pacing=HostPacing(),
    )
    request = BoardRequest(provider="greenhouse", slug="cut", url="https://cut.cost.example/l")
    snapshot = fetch_board_job(_Overruns(), fetcher, request, time.monotonic() + 0.1, 0.1)
    assert snapshot.status == "failed" and "board deadline" in (snapshot.error or "")
    assert (snapshot.fetch_requests, snapshot.detail_fetches) == (1, 0)

    # the coordinator's half of the cap records the thread's snapshot later, keeping its counts
    carried = board_deadline_snapshot(request.url, 0.1, 0.2, counts_from=snapshot)
    assert (carried.fetch_requests, carried.request_seconds, carried.detail_fetches) == (
        snapshot.fetch_requests, snapshot.request_seconds, snapshot.detail_fetches,
    )


def test_a_detail_the_loop_stops_before_is_not_counted(tmp_path: Path) -> None:
    fetcher = Fetcher(_settings(tmp_path), pacing=HostPacing())
    with fetcher.under_deadline(time.monotonic() + 0.01, 0.01) as clock:  # too close to fit one
        errors: list[str] = []
        assert detail_phase_stops(fetcher, kept=True, left=4, errors=errors)
        assert clock.details == 0
        assert not detail_phase_stops(fetcher, kept=False, left=4, errors=errors)
        assert clock.details == 1  # nothing kept yet, so it goes out and is counted
    fetcher.count_detail()  # outside a board: no clock to count on, and no error


def test_a_request_its_clock_refuses_before_sending_is_not_the_boards(tmp_path: Path) -> None:
    """Real time: the host owes 0.25 s of pacing and the board has 0.05 s left, so the request is
    refused after its pacing and never reaches the transport."""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200)

    fetcher = Fetcher(
        _settings(tmp_path), client=httpx.Client(transport=httpx.MockTransport(handler)),
        pacing=HostPacing(),
    )
    fetcher.get("https://paced.cost.example/x")  # outside a board: stamps the host
    with fetcher.under_deadline(time.monotonic() + 0.05, 0.05) as clock:
        with pytest.raises(FetchFailure):
            fetcher.get("https://paced.cost.example/x")
    assert len(sent) == 1
    assert (clock.requests, clock.request_seconds) == (0, 0.0)


@pytest.mark.usefixtures("no_real_sleep")
def test_a_retried_request_is_one_request_of_the_board(tmp_path: Path) -> None:
    answers = iter([httpx.Response(503), httpx.Response(200)])
    fetcher = Fetcher(
        _settings(tmp_path, retry_attempts=2),
        client=httpx.Client(transport=httpx.MockTransport(lambda _: next(answers))),
        pacing=HostPacing(),
    )
    with fetcher.under_deadline(time.monotonic() + 30, 30) as clock:
        fetcher.get("https://retry.cost.example/x")
    assert clock.requests == 1
    assert fetcher.host_costs()["retry.cost.example"].attempts == 2  # two sends, one request
