import gzip
import json
import socket
import ssl
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpcore
import httpx
import pytest
import respx

from boardwatch.core import politeness
from boardwatch.core.models import ResponseValidators
from boardwatch.core.politeness import PER_HOST_DELAY_FLOOR, Fetcher, FetchFailure
from boardwatch.core.settings import Settings
from boardwatch.providers.base import detail_phase_stops

#: Before 3.13, `time.monotonic()` on Windows is `GetTickCount64`, which ticks every ~15.6 ms (3.13
#: moved it to `QueryPerformanceCounter`). A 0.3 s sleep then reads back as 0.296-0.297 s, which
#: fails the two tests below that assert a 0.3 s lower bound (T251: 3.11 and 3.12 only, every
#: night). Two reads a few microseconds apart also return the SAME value, which made `_bounded`'s
#: `left < timeout` false and a clamped timeout the caller's own; it is `<=` now (T272).
_coarse_windows_clock = pytest.mark.skipif(
    sys.platform == "win32" and sys.version_info < (3, 13),
    reason="time.monotonic() ticks at ~15.6 ms on Windows before Python 3.13",
)


def test_a_timeout_the_deadline_clamps_to_exactly_is_the_deadlines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T272. Where the clock is coarse (Windows before Python 3.13), the time left can read
    EXACTLY the caller's own timeout, and a strict `<` then called the clamp the caller's own: a
    timeout that ended at the deadline surfaced as a plain `TimeoutException`. A frozen clock puts
    both at 5 s. The control is a caller's timeout a second SHORTER than the time left, which is
    still the caller's own."""
    monkeypatch.setattr(politeness, "time", SimpleNamespace(monotonic=lambda: 100.0))

    def timed_out(_timeout: float | None) -> None:
        raise httpcore.ReadTimeout("timed out")

    politeness._REQUEST_DEADLINE.at = 105.0
    try:
        with pytest.raises(politeness.DeadlineExceeded):
            politeness._bounded(timed_out, 5.0)
        with pytest.raises(httpcore.ReadTimeout) as own:
            politeness._bounded(timed_out, 4.0)
        assert not isinstance(own.value, politeness.DeadlineExceeded)
    finally:
        del politeness._REQUEST_DEADLINE.at


def _settings(tmp_path: Path, delay: float = 0.25, retries: int = 3) -> Settings:
    return Settings(
        data_dir=tmp_path, config_dir=tmp_path,
        per_host_delay_seconds=delay, retry_attempts=retries,
    )


def _fetcher(tmp_path: Path, delay: float = 0.25, retries: int = 3) -> Fetcher:
    return Fetcher(_settings(tmp_path, delay=delay, retries=retries))


def test_pacing_floor_enforced(tmp_path: Path) -> None:
    # Settings now enforces ge=0.25, so the Fetcher's internal floor is defense-in-depth.
    # Verify the floor constant is still accessible and the Fetcher clamps correctly for
    # any future path that could bypass Settings validation.
    fetcher = Fetcher(_settings(tmp_path, delay=0.25))
    assert fetcher.effective_delay == 0.25
    assert PER_HOST_DELAY_FLOOR == 0.25


def test_identifying_user_agent(tmp_path: Path) -> None:
    with respx.mock:
        route = respx.get("https://a.example/x").mock(return_value=httpx.Response(200))
        Fetcher(_settings(tmp_path)).get("https://a.example/x")
    ua = route.calls[0].request.headers["User-Agent"]
    assert ua.startswith("boardwatch/") and "github.com" in ua


def test_same_host_requests_serialize(tmp_path: Path) -> None:
    starts: list[float] = []

    def slow(_request: httpx.Request) -> httpx.Response:
        starts.append(time.monotonic())
        time.sleep(0.1)
        return httpx.Response(200)

    with respx.mock:
        respx.get("https://same.example/x").mock(side_effect=slow)
        fetcher = Fetcher(_settings(tmp_path))
        threads = [
            threading.Thread(target=fetcher.get, args=("https://same.example/x",))
            for _ in range(3)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    starts.sort()
    gaps = [b - a for a, b in zip(starts, starts[1:], strict=False)]
    # serialized: each start waits for the previous request (0.1 s) + the 0.25 s floor
    assert all(gap >= PER_HOST_DELAY_FLOOR for gap in gaps), gaps


# Sized for a contended machine, not for the fastest possible test. The suite runs under
# `-n auto`, so the ~30 ms of runnable work between the two thread starts competes with one
# worker per core; a threshold close to the serialized time turns that scheduling noise into
# a red gate on a run where nothing is wrong. The threshold sits at the MIDPOINT of the two
# outcomes, which is what maximises headroom on both sides.
_OVERLAP_SLEEP = 1.0
_OVERLAP_MAX = 1.5 * _OVERLAP_SLEEP  # overlapped ~1x, serialized >= 2x


def test_different_hosts_overlap(tmp_path: Path) -> None:
    def slow(_request: httpx.Request) -> httpx.Response:
        time.sleep(_OVERLAP_SLEEP)
        return httpx.Response(200)

    with respx.mock:
        respx.get("https://h1.example/x").mock(side_effect=slow)
        respx.get("https://h2.example/x").mock(side_effect=slow)
        fetcher = Fetcher(_settings(tmp_path))
        t0 = time.monotonic()
        threads = [
            threading.Thread(target=fetcher.get, args=(url,))
            for url in ("https://h1.example/x", "https://h2.example/x")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        elapsed = time.monotonic() - t0
    assert elapsed < _OVERLAP_MAX, elapsed


def test_retry_after_honored_on_429(tmp_path: Path) -> None:
    with respx.mock:
        respx.get("https://r.example/x").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "1"}),
                httpx.Response(200),
            ]
        )
        t0 = time.monotonic()
        result = Fetcher(_settings(tmp_path)).get("https://r.example/x")
        elapsed = time.monotonic() - t0
    assert result.status_code == 200
    assert elapsed >= 1.0, elapsed


@pytest.mark.usefixtures("no_real_sleep")
def test_retries_exhausted_surface_typed_failure(tmp_path: Path) -> None:
    with respx.mock:
        route = respx.get("https://down.example/x").mock(return_value=httpx.Response(503))
        with pytest.raises(FetchFailure):
            Fetcher(_settings(tmp_path, retries=2)).get("https://down.example/x")
    assert route.call_count == 2


def test_non_retryable_4xx_fails_fast_with_status(tmp_path: Path) -> None:
    with respx.mock:
        route = respx.get("https://gone.example/x").mock(return_value=httpx.Response(404))
        with pytest.raises(FetchFailure) as excinfo:
            Fetcher(_settings(tmp_path)).get("https://gone.example/x")
    assert route.call_count == 1
    assert excinfo.value.status_code == 404


def test_conditional_get_sends_validators_and_surfaces_304(tmp_path: Path) -> None:
    with respx.mock:
        route = respx.get("https://c.example/x").mock(return_value=httpx.Response(304))
        result = Fetcher(_settings(tmp_path)).get(
            "https://c.example/x",
            validators=ResponseValidators(etag='W/"v1"', last_modified="Mon, 01 Jun 2026 00:00:00 GMT"),
        )
    sent = route.calls[0].request.headers
    assert sent["If-None-Match"] == 'W/"v1"'
    assert sent["If-Modified-Since"] == "Mon, 01 Jun 2026 00:00:00 GMT"
    assert result.not_modified is True
    assert result.observed_validators is None  # a 304 carries no new inventory or validators


def test_observed_validators_returned_on_200(tmp_path: Path) -> None:
    with respx.mock:
        respx.get("https://v.example/x").mock(
            return_value=httpx.Response(
                200,
                headers={"ETag": 'W/"v2"', "Last-Modified": "Tue, 02 Jun 2026 00:00:00 GMT"},
                content=b"{}",
            )
        )
        result = Fetcher(_settings(tmp_path)).get("https://v.example/x")
    assert result.observed_validators == ResponseValidators(
        etag='W/"v2"', last_modified="Tue, 02 Jun 2026 00:00:00 GMT"
    )


def test_no_db_side_effects_from_any_fetch_path(tmp_path: Path) -> None:
    """Issue #5: no fetch path touches the DB (runtime proof; the AST lint in
    test_import_hygiene.py is the structural proof)."""
    from sqlalchemy import func, select

    from boardwatch.store import tables
    from boardwatch.store.db import ensure_schema, get_engine

    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)

    def row_counts() -> list[tuple[str, int]]:
        with engine.connect() as conn:
            return [
                (name, int(conn.execute(select(func.count()).select_from(table)).scalar_one()))
                for name, table in sorted(tables.metadata.tables.items())
            ]

    before = row_counts()
    fetcher = Fetcher(_settings(tmp_path, retries=1))
    with respx.mock:
        respx.get("https://ok.example/x").mock(
            return_value=httpx.Response(200, headers={"ETag": "e"})
        )
        respx.get("https://nm.example/x").mock(return_value=httpx.Response(304))
        respx.get("https://bad.example/x").mock(return_value=httpx.Response(503))
        fetcher.get("https://ok.example/x")
        fetcher.get(
            "https://nm.example/x", validators=ResponseValidators(etag="e", last_modified=None)
        )
        with pytest.raises(FetchFailure):
            fetcher.get("https://bad.example/x")
    assert row_counts() == before


def test_post_json_sends_the_body_and_returns_content(tmp_path: Path) -> None:
    fetcher = _fetcher(tmp_path)
    with respx.mock:
        route = respx.post("https://api.example.com/jobs").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )
        result = fetcher.post_json("https://api.example.com/jobs", {"limit": 20, "offset": 0})
    assert result.status_code == 200
    assert json.loads(route.calls[0].request.content) == {"limit": 20, "offset": 0}


def test_post_json_paces_the_same_host(tmp_path: Path) -> None:
    fetcher = _fetcher(tmp_path)
    with respx.mock:
        respx.post("https://api.example.com/jobs").mock(
            return_value=httpx.Response(200, json={})
        )
        started = time.monotonic()
        fetcher.post_json("https://api.example.com/jobs", {})
        fetcher.post_json("https://api.example.com/jobs", {})
    assert time.monotonic() - started >= 0.25  # PER_HOST_DELAY_FLOOR


@pytest.mark.usefixtures("no_real_sleep")
def test_post_json_retries_retryable_status(tmp_path: Path) -> None:
    with respx.mock:
        route = respx.post("https://api.example.com/jobs").mock(
            side_effect=[httpx.Response(503), httpx.Response(200, json={})]
        )
        # retry_attempts=1 in _fetcher would not retry; build one that does
        fetcher = Fetcher(
            Settings(
                data_dir=tmp_path, config_dir=tmp_path, retry_attempts=2,
                per_host_delay_seconds=0.25,
            )
        )
        assert fetcher.post_json("https://api.example.com/jobs", {}).status_code == 200
    assert route.call_count == 2


def test_post_json_non_retryable_4xx_carries_status(tmp_path: Path) -> None:
    fetcher = _fetcher(tmp_path)
    with respx.mock:
        respx.post("https://api.example.com/jobs").mock(return_value=httpx.Response(400))
        with pytest.raises(FetchFailure) as exc:
            fetcher.post_json("https://api.example.com/jobs", {})
    assert exc.value.status_code == 400


def test_too_many_redirects_becomes_fetch_failure(tmp_path: Path) -> None:
    # follow_redirects=True makes this live-reachable. TooManyRedirects is a RequestError but
    # NOT a TransportError, so before this change it escaped Fetcher.get's conversion AND
    # every provider's `except FetchFailure`, and tracebacked doctor's probe_health.
    fetcher = _fetcher(tmp_path)
    with respx.mock:
        respx.get("https://loop.example.com/").mock(
            side_effect=httpx.TooManyRedirects("too many redirects")
        )
        with pytest.raises(FetchFailure) as exc:
            fetcher.get("https://loop.example.com/")
    assert exc.value.status_code is None  # -> health_from_failure gives UNREACHABLE


def test_decoding_error_becomes_fetch_failure(tmp_path: Path) -> None:
    fetcher = _fetcher(tmp_path)
    with respx.mock:
        respx.get("https://bad.example.com/").mock(
            side_effect=httpx.DecodingError("bad gzip")
        )
        with pytest.raises(FetchFailure):
            fetcher.get("https://bad.example.com/")


def test_request_error_is_not_retried(tmp_path: Path) -> None:
    # only the CONVERSION widens to RequestError; the retry predicate stays
    # (TransportError, _RetryableStatus), so a redirect loop fails fast
    fetcher = Fetcher(
        Settings(
            data_dir=tmp_path, config_dir=tmp_path, retry_attempts=3,
            per_host_delay_seconds=0.25,
        )
    )
    with respx.mock:
        route = respx.get("https://loop.example.com/").mock(
            side_effect=httpx.TooManyRedirects("too many redirects")
        )
        with pytest.raises(FetchFailure):
            fetcher.get("https://loop.example.com/")
    assert route.call_count == 1


# --------------------------------------------------------------------------------------
# Where the per-host clock is stamped (`pace_from_request_start`)
# --------------------------------------------------------------------------------------

# Deliberately ABOVE PER_HOST_DELAY_FLOOR, so an implementation that ignored the configured
# delay and paced on the floor instead would be caught here rather than pass by coincidence.
DELAY = 0.5
# What a response costs to answer. Under DELAY, so pacing from the request START has something
# to absorb. Both are binary-exact fractions, so DELAY - WORK is exact and the assertions below
# can be equalities rather than tolerances.
WORK = 0.125


class _FakeTime:
    """Stands in for the `time` module INSIDE `politeness`, which uses only these two calls.

    Rebinding that one module-level name is narrower than patching `time` itself: the real
    module keeps working everywhere else in the process, httpx and tenacity included.

    Nothing here waits. `sleep` records what it was asked for and advances the clock by exactly
    that much, so the pacing under test is read off directly instead of being inferred from
    elapsed wall time. Inferring it is what made the previous version of these tests flaky: the
    gap they measured was between two respx handler entries, so it carried the dispatch jitter
    either side of the stamp, and a few hundred microseconds of it straddled an exact bound.
    Both of the failures were on the low side, 0.24889 and 0.24985 against a required 0.25.
    """

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _pacing_waits(tmp_path: Path, *, from_start: bool, work: float, n: int = 3) -> list[float]:
    """What `_pace` waited before each of `n` sequential same-host GETs that each cost `work`.

    The list is the entire observation, and its LENGTH carries as much as its values: `[]` means
    the fetcher never had to wait at all, and two entries before three requests means it waited
    once ahead of every request after the first.
    """
    clock = _FakeTime()
    settings = Settings(
        data_dir=tmp_path,
        config_dir=tmp_path,
        per_host_delay_seconds=DELAY,
        pace_from_request_start=from_start,
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        clock.advance(work)  # answering the request costs `work`, charged on the fake clock
        return httpx.Response(200)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(politeness, "time", clock)
        with respx.mock:
            respx.get("https://paced.example/x").mock(side_effect=handler)
            fetcher = Fetcher(settings)
            for _ in range(n):
                fetcher.get("https://paced.example/x")
    return clock.slept


def test_pacing_from_request_end_charges_the_response_time_on_top(tmp_path: Path) -> None:
    """The shipped default: the delay is measured from when the previous request FINISHED.

    So the fetcher waits the whole delay every time, however long the response took, and the
    host sees one request per DELAY + WORK rather than one per DELAY. That is the gap D-344
    sized at 28.4 minutes off a run — ~0.6 req/s at a 0.67 s response, not the 1.0 the delay
    reads as.
    """
    waits = _pacing_waits(tmp_path, from_start=False, work=WORK)
    assert waits == [0.5, 0.5], waits  # the full delay, with the 0.125 s response ON TOP


def test_pacing_from_request_start_absorbs_the_response_time(tmp_path: Path) -> None:
    """The discriminating half: with the flag on, the response time comes OUT of the delay.

    Against the request-END implementation every wait is the full 0.5 instead of 0.375, so this
    is the assertion that fails if the flag is not read. The waits are still POSITIVE, which is
    the other half of the claim: the flag moves where the delay is measured from, and is not a
    licence to drop the delay.
    """
    waits = _pacing_waits(tmp_path, from_start=True, work=WORK)
    assert waits == [0.375, 0.375], waits  # DELAY less the 0.125 s the response already cost


def test_a_response_slower_than_the_delay_is_its_own_pacing(tmp_path: Path) -> None:
    """A response that outlasts the delay leaves nothing to wait for, so the fetcher never waits.

    Without this the flag reads as "1/delay always"; a 0.75 s response under a 0.5 s delay can
    only ever be one request per 0.75 s, and asserting a faster rate would be asserting one the
    transport cannot produce. It discriminates too — the request-END implementation waits the
    full delay after a slow response exactly as it does after a fast one, so it reports
    `[0.5, 0.5]` here.
    """
    waits = _pacing_waits(tmp_path, from_start=True, work=0.75)
    assert waits == [], waits


def test_caller_headers_ride_along_on_a_get(tmp_path: Path) -> None:
    """The seam the hiring.cafe search route needs, asserted where it is implemented.

    Written as a header the client's own defaults would otherwise supply (`Accept`), because a
    header httpx never sets would pass even if the merge dropped the caller's value onto an
    empty dict AFTER the client had already applied its own.
    """
    with respx.mock:
        route = respx.get("https://h.example/x").mock(return_value=httpx.Response(200))
        Fetcher(_settings(tmp_path)).get("https://h.example/x", headers={"Accept": "text/html"})
    sent = route.calls[0].request.headers
    assert sent["Accept"] == "text/html"
    # The client's own identity still rides: caller headers ADD, they do not replace the set.
    assert sent["User-Agent"].startswith("boardwatch/")


def test_caller_headers_cannot_suppress_a_conditional_get(tmp_path: Path) -> None:
    """Validators are merged OVER caller headers, and this is the assertion that pins it.

    A caller that could clear `If-None-Match` would silently turn every conditional GET on that
    path into an unconditional one -- the board would refetch a full payload forever, report
    `complete` rather than `unchanged`, and no counter would name the cause.
    """
    with respx.mock:
        route = respx.get("https://i.example/x").mock(return_value=httpx.Response(304))
        Fetcher(_settings(tmp_path)).get(
            "https://i.example/x",
            validators=ResponseValidators(etag='W/"v9"', last_modified=None),
            headers={"If-None-Match": 'W/"caller-wins"', "Accept": "text/html"},
        )
    sent = route.calls[0].request.headers
    assert sent["If-None-Match"] == 'W/"v9"'
    assert sent["Accept"] == "text/html"


def test_post_json_sends_no_caller_headers_because_it_takes_none(tmp_path: Path) -> None:
    """`post_json` is Workday's path and deliberately keeps the identifying default set.

    Pinned so that widening the GET seam does not quietly widen this one: the POST body path
    serves the six ATS providers, which get the honest `boardwatch/` UA under the D22 politeness
    contract, and nothing about the aggregator's edge behaviour is a reason to change that.
    """
    with respx.mock:
        route = respx.post("https://j.example/x").mock(return_value=httpx.Response(200, json={}))
        Fetcher(_settings(tmp_path)).post_json("https://j.example/x", {"a": 1})
    sent = route.calls[0].request.headers
    assert sent["User-Agent"].startswith("boardwatch/")
    assert "Sec-Fetch-Mode" not in sent


def test_an_hour_long_retry_after_is_refused_rather_than_slept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T13. `Retry-After` was honoured uncapped, inside the per-host lock. One 429 carrying
    `Retry-After: 3600` parked every board on that host for an HOUR — and the shared-host
    providers are the ones where that matters: Greenhouse, Lever and SmartRecruiters each
    serve their whole fleet from one host, so a single tenant's rate limit stalled the scan.

    A wait longer than the cap is not a wait, it is an outage, so it is reported as one. It
    reuses `FetchFailure` with `status_code=None`, which `providers.base.health_from_failure`
    already maps to `BoardHealth.UNREACHABLE` — the typed outcome a dead host gets — rather
    than adding a member to that closed catalog.
    """
    slept: list[float] = []
    monkeypatch.setattr(politeness.time, "sleep", lambda seconds: slept.append(seconds))
    with respx.mock:
        route = respx.get("https://slow.example/x").mock(
            return_value=httpx.Response(429, headers={"Retry-After": "3600"})
        )
        with pytest.raises(FetchFailure) as caught:
            _fetcher(tmp_path).get("https://slow.example/x")

    assert max(slept, default=0.0) <= politeness.RETRY_AFTER_CAP_SECONDS, slept
    assert caught.value.status_code is None, "a capped Retry-After must read as unreachable"
    assert "3600" in str(caught.value)
    assert route.call_count == 1, "it must not keep retrying a host that asked for an hour"


def test_a_retry_after_inside_the_cap_is_still_honoured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control. The cap must not turn every 429 into an outage — a host asking for a few
    seconds is being polite, and that is the whole point of the header."""
    slept: list[float] = []
    monkeypatch.setattr(politeness.time, "sleep", lambda seconds: slept.append(seconds))
    with respx.mock:
        respx.get("https://ok.example/x").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "5"}),
                httpx.Response(200),
            ]
        )
        result = _fetcher(tmp_path).get("https://ok.example/x")
    assert result.status_code == 200
    assert max(slept, default=0.0) >= 5.0, slept


# --------------------------------------------------------------------------------------
# T41 (D-475) — pacing state is per PROCESS, not per `Fetcher` instance
# --------------------------------------------------------------------------------------


def test_two_fetcher_instances_pace_one_shared_host_together(tmp_path: Path) -> None:
    """`_guard`, `_host_locks` and `_last_request_at` used to live on the `Fetcher`
    INSTANCE, so two instances built by the same process — the scan's own and the lane
    stage's `_lane_fetcher(settings)` — paced a host they both reach independently of each
    other. The pacing promise a `per_host_delay_seconds` makes to a third party is per
    PROCESS: a host reached by two instances must still see one request stream.

    Two SEPARATE `Fetcher` instances hit the SAME host back-to-back (sequentially, one
    thread). Against a shared registry the second instance's request must wait out the
    first instance's pacing, so the two starts land at least `per_host_delay_seconds`
    apart. Against the (unchanged) per-instance state the two instances share nothing and
    the gap collapses to ~0 — that is the red this test is meant to catch.
    """
    starts: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        starts.append(time.monotonic())
        return httpx.Response(200)

    with respx.mock:
        respx.get("https://shared.example/x").mock(side_effect=handler)
        settings = _settings(tmp_path, delay=1.0)
        Fetcher(settings).get("https://shared.example/x")
        Fetcher(settings).get("https://shared.example/x")

    assert len(starts) == 2
    gap = starts[1] - starts[0]
    assert gap >= 0.95, gap


def test_two_fetcher_instances_on_different_hosts_still_overlap(tmp_path: Path) -> None:
    """The control for the test above. A shared registry paces a host both instances
    reach — it must NOT pace two instances against each other on hosts that differ, or
    every unrelated `Fetcher` in the process would slow every other one down."""
    starts: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        starts.append(time.monotonic())
        return httpx.Response(200)

    with respx.mock:
        respx.get("https://one.example/x").mock(side_effect=handler)
        respx.get("https://two.example/x").mock(side_effect=handler)
        settings = _settings(tmp_path, delay=1.0)
        # Both built BEFORE either request, so the gap is the second request's wait alone. Built
        # between them, a `Fetcher`'s own setup counted: 0.593 s on a windows-latest runner
        # (2026-11-15 nightly), over the bound with no pacing at all.
        first, second = Fetcher(settings), Fetcher(settings)
        first.get("https://one.example/x")
        second.get("https://two.example/x")

    gap = starts[1] - starts[0]
    assert gap < 0.5, gap


def _trickle(chunks: int, interval: float) -> Iterator[bytes]:
    for _ in range(chunks):
        time.sleep(interval)
        yield b"x"


def test_a_trickling_body_ends_at_the_fetch_deadline_and_is_not_retried(tmp_path: Path) -> None:
    """T192. httpx's timeout is per operation, so a server that sends one byte every 0.1s never
    trips it. Forty bytes is 4s of trickle — "forever" against a 0.5s deadline — kept finite so
    a regression fails on its assertions instead of hanging the suite."""
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, content=_trickle(40, 0.1))

    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 0.5})
    fetcher = Fetcher(settings, client=httpx.Client(transport=httpx.MockTransport(handler)))
    started = time.monotonic()
    with pytest.raises(FetchFailure, match=r"fetch deadline 0\.5s exceeded") as info:
        fetcher.get("https://trickle.example/x")
    assert time.monotonic() - started < 1.5
    assert info.value.status_code is None  # the transport-level shape -> UNREACHABLE
    # Not retried: reconnecting to a host that trickled for the whole budget stalls again.
    assert calls == [1]


def test_a_request_past_the_board_deadline_fails_at_once_without_sending(tmp_path: Path) -> None:
    """T192c. Under `under_deadline`, a request that STARTS past the board's instant is refused
    before the lock, the pacing and the send, in the fetch deadline's own shape — not retried."""
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, content=b"ok")

    fetcher = Fetcher(
        _settings(tmp_path), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with fetcher.under_deadline(time.monotonic() - 1.0, 7.0) as clock:
        with pytest.raises(FetchFailure, match=r"board deadline 7s exceeded") as info:
            fetcher.get("https://board.example/x")
    assert info.value.status_code is None
    assert calls == []
    assert clock.tripped  # T228: what `fetch_board_job` reads to fail the board at its cap
    assert fetcher.get("https://board.example/x").content == b"ok"  # the scope is cleared


def test_a_request_in_flight_trips_at_the_board_deadline(tmp_path: Path) -> None:
    """T192c. The effective deadline is `min(request, board)`: a body trickling under a
    generous fetch deadline ends at the board's instant, at the next raw chunk."""
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, content=_trickle(40, 0.1))

    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 30.0})
    fetcher = Fetcher(settings, client=httpx.Client(transport=httpx.MockTransport(handler)))
    started = time.monotonic()
    with fetcher.under_deadline(started + 0.3, 0.3):
        with pytest.raises(FetchFailure, match=r"board deadline 0\.3s exceeded"):
            fetcher.get("https://board-trickle.example/x")
    assert time.monotonic() - started < 1.0
    assert calls == [1]


def test_a_request_that_fails_on_its_own_deadline_leaves_the_board_clock_clear(
    tmp_path: Path,
) -> None:
    """T228. Control: `tripped` fails a board at its cap, so a request that succeeds, or fails on
    its OWN fetch deadline, under a board scope with time left must not set it."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "own-deadline.example":
            return httpx.Response(200, content=_trickle(40, 0.1))
        return httpx.Response(200, content=b"ok")

    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 0.2})
    fetcher = Fetcher(
        settings, client=httpx.Client(transport=httpx.MockTransport(handler)),
        pacing=politeness.HostPacing(),
    )
    with fetcher.under_deadline(time.monotonic() + 30.0, 30.0) as clock:
        assert fetcher.get("https://in-time.example/x").content == b"ok"
        with pytest.raises(FetchFailure, match=r"fetch deadline 0\.2s exceeded"):
            fetcher.get("https://own-deadline.example/x")
    assert not clock.tripped


def test_a_request_fits_the_board_only_with_a_fetch_deadline_and_a_delay_left(
    tmp_path: Path,
) -> None:
    """T243. A request started with more than one pacing delay plus one fetch deadline left on
    the board's clock is ended by its own clock, never the board's, so a provider can stop
    starting detail fetches while the board can still return what it fetched. Asking never trips
    the clock."""
    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 10.0})
    fetcher = Fetcher(settings)
    assert fetcher.request_fits_board_deadline()  # no board on this thread
    with fetcher.under_deadline(time.monotonic() + 30.0, 30.0) as clock:
        assert fetcher.request_fits_board_deadline()
        clock.at = time.monotonic() + 10.1  # a fetch deadline left, but not the delay too
        assert not fetcher.request_fits_board_deadline()
        clock.at = time.monotonic() + 10.5
        assert fetcher.request_fits_board_deadline()
        clock.at = time.monotonic() - 1.0
        assert not fetcher.request_fits_board_deadline()
    assert not clock.tripped


@_coarse_windows_clock
def test_a_request_fits_the_board_on_the_slowest_request_it_has_seen(tmp_path: Path) -> None:
    """T243 round 2. Once the board has made a request, the estimate is one pacing delay plus
    TWICE the slowest request it has seen — not the whole fetch deadline, which made a valid 30 s
    cap refuse every detail under the default 240 s one. The doubling is headroom: a live mtb
    probe at cap 600 ended 3.3 s under the cap with the estimate at one slowest request, and a
    request slower than every earlier one is then cut and the board keeps nothing."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/slow":
            time.sleep(0.3)
        return httpx.Response(200, content=b"ok")

    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 240.0})
    fetcher = Fetcher(
        settings, client=httpx.Client(transport=httpx.MockTransport(handler)),
        pacing=politeness.HostPacing(),
    )
    with fetcher.under_deadline(time.monotonic() + 30.0, 30.0) as clock:
        fetcher.get("https://quick.example/fast")
        assert fetcher.request_fits_board_deadline()  # 30 s left, a quick request seen
        clock.at = time.monotonic() + 0.5
        assert fetcher.request_fits_board_deadline()  # 0.25 s delay + a few ms < 0.5 s
        clock.at = time.monotonic() + 30.0
        fetcher.get("https://slow.example/slow")
        # Margins from the MEASURED slowest request, never fixed ones: a loaded CI runner makes
        # the 0.3 s request take longer, and a fixed 0.95 s margin failed on macOS.
        slowest = clock.slowest
        assert slowest is not None and slowest >= 0.3
        delay = fetcher.effective_delay
        clock.at = time.monotonic() + delay + slowest + 0.05
        assert not fetcher.request_fits_board_deadline()  # room for one slowest, not two
        clock.at = time.monotonic() + delay + 2 * slowest + 0.5
        assert fetcher.request_fits_board_deadline()
    assert not clock.tripped


def test_a_detail_phase_stops_only_once_a_posting_is_kept_and_no_request_fits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T248. The one stop every detail loop shares (Workday, SmartRecruiters, OracleHCM,
    Eightfold, Phenom, Apple). It fires only when BOTH hold: the board's clock has no room for a
    request, and a posting has been kept (T243's progress guarantee: a stop before that would
    leave a `partial` that kept nothing, every scan). Firing notes the deferral in `errors`."""
    fetcher = _fetcher(tmp_path)
    fits = [True]
    monkeypatch.setattr(fetcher, "request_fits_board_deadline", lambda: fits[0])
    errors: list[str] = []

    assert not detail_phase_stops(fetcher, kept=True, left=3, errors=errors)
    fits[0] = False
    assert not detail_phase_stops(fetcher, kept=False, left=3, errors=errors)
    assert errors == []
    assert detail_phase_stops(fetcher, kept=True, left=3, errors=errors)
    assert len(errors) == 1
    assert "3 unseen postings deferred to the next scan" in errors[0]


def test_the_board_deadline_is_per_thread(tmp_path: Path) -> None:
    """T192c. One `Fetcher` serves every worker: one board's expired scope must not fail a
    request another thread makes."""
    fetcher = Fetcher(
        _settings(tmp_path),
        client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200))),
    )
    results: list[int] = []
    with fetcher.under_deadline(time.monotonic() - 1.0, 1.0):
        other = threading.Thread(
            target=lambda: results.append(fetcher.get("https://other.example/x").status_code)
        )
        other.start()
        other.join()
    assert results == [200]


def test_a_chunked_body_that_finishes_in_time_is_returned_unchanged(tmp_path: Path) -> None:
    """Control: streaming the body under the deadline must not change what a request returns."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=iter([b'{"a":', b" 1}"]), headers={"ETag": '"v1"'}
        )

    fetcher = Fetcher(
        _settings(tmp_path), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    result = fetcher.get("https://quick.example/x")
    assert result == politeness.FetchResult(
        200, b'{"a": 1}', False, ResponseValidators(etag='"v1"', last_modified=None),
        "https://quick.example/x",
    )


def _gzip_with_comment(payload: bytes, comment_len: int) -> bytes:
    """A valid gzip member whose header carries an FCOMMENT field: the decoder has to consume
    every comment byte before it can emit anything, so those bytes decode to nothing."""
    member = gzip.compress(payload, mtime=0)
    return member[:3] + b"\x10" + member[4:10] + b"c" * comment_len + b"\x00" + member[10:]


def test_a_compressed_body_trickling_raw_bytes_ends_at_the_fetch_deadline(tmp_path: Path) -> None:
    """T192b. A gzip body can trickle raw bytes for a long time while decoding to nothing, so a
    clock checked per DECODED chunk is never looked at. It must be checked per raw chunk."""
    member = _gzip_with_comment(b'{"a": 1}', 40)

    def body() -> Iterator[bytes]:
        yield member[:10]
        for i in range(10, 51):  # the comment and its terminator: ~4s decoding to nothing
            time.sleep(0.1)
            yield member[i : i + 1]
        yield member[51:]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body(), headers={"Content-Encoding": "gzip"})

    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 0.5})
    fetcher = Fetcher(settings, client=httpx.Client(transport=httpx.MockTransport(handler)))
    started = time.monotonic()
    with pytest.raises(FetchFailure, match=r"fetch deadline 0\.5s exceeded"):
        fetcher.get("https://gzip-trickle.example/x")
    assert time.monotonic() - started < 1.5


def _equivalence_handler(request: httpx.Request) -> httpx.Response:
    # Iterator bodies, as a network transport's are: an in-memory `content=b"..."` response
    # arrives already read, and would never reach the raw read under test.
    body = b'{"name": "caf\xc3\xa9"}'
    if request.url.path == "/gzip":
        return httpx.Response(
            200, content=iter([gzip.compress(body)]),
            headers={"Content-Encoding": "gzip", "ETag": '"g"'},
        )
    if request.url.path == "/charset":
        return httpx.Response(
            200, content=iter(["café".encode("latin-1")]),
            headers={"Content-Type": "text/plain; charset=latin-1"},
        )
    if request.url.path == "/json":
        return httpx.Response(
            200, content=iter([body]), headers={"Content-Type": "application/json"}
        )
    return httpx.Response(200, content=iter([body]))


@pytest.mark.parametrize("path", ["/gzip", "/identity", "/charset", "/json"])
def test_the_raw_read_decodes_exactly_as_the_eager_read(tmp_path: Path, path: str) -> None:
    """Control for T192b's raw read: the rebuilt response is the eager one, attribute for
    attribute — decoded content, text, encoding, headers, URL — and so is the FetchResult."""
    url = f"https://same.example{path}"
    client = httpx.Client(transport=httpx.MockTransport(_equivalence_handler))
    eager = client.request("GET", url)
    fetcher = Fetcher(_settings(tmp_path), client=client)

    rebuilt = fetcher._read_response(
        client.build_request("GET", url), url, time.monotonic() + 60
    )
    assert (rebuilt.status_code, rebuilt.content, rebuilt.text, rebuilt.encoding) == (
        eager.status_code, eager.content, eager.text, eager.encoding
    )
    assert rebuilt.headers.multi_items() == eager.headers.multi_items()
    assert rebuilt.url == eager.url
    if path != "/charset":
        assert rebuilt.json() == eager.json()

    result = fetcher.get(url)
    assert (result.content, result.final_url) == (eager.content, str(eager.url))


def test_a_non_200_whose_body_read_fails_is_retried_as_a_transport_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T192b. The eager read consumed every body before the status was looked at, so a 404
    whose body read raised was a TRANSPORT error: retried, and on exhaustion `status_code=None`
    (UNREACHABLE). Classifying the 404 before its body is read would make it DEAD instead."""
    monkeypatch.setattr(politeness.time, "sleep", lambda _seconds: None)
    calls: list[int] = []

    def broken_body() -> Iterator[bytes]:
        yield b"<html>"
        raise httpx.ReadError("connection reset mid-body")

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(404, content=broken_body())

    fetcher = Fetcher(
        _settings(tmp_path, retries=3), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(FetchFailure, match="transport error after 3 attempts") as info:
        fetcher.get("https://reset.example/x")
    assert info.value.status_code is None
    assert calls == [1, 1, 1]


def test_a_redirect_whose_body_trickles_ends_at_the_fetch_deadline(tmp_path: Path) -> None:
    """T192b. With `follow_redirects=True` httpx reads a redirect's body itself before the
    stream is handed back, so a trickled 302 body escaped the clock entirely."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/end"}, content=_trickle(40, 0.1))
        return httpx.Response(200, content=iter([b"ok"]))

    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 0.5})
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    started = time.monotonic()
    with pytest.raises(FetchFailure, match=r"fetch deadline 0\.5s exceeded"):
        Fetcher(settings, client=client).get("https://hop.example/start")
    assert time.monotonic() - started < 1.5


def _redirecting(request: httpx.Request) -> httpx.Response:
    if request.url.path in ("/a", "/b"):
        target = "https://other.example/final" if request.url.path == "/a" else "/gone"
        return httpx.Response(301, headers={"Location": target}, content=iter([b"moved"]))
    if request.url.path == "/loop":
        return httpx.Response(302, headers={"Location": "/loop"}, content=iter([b""]))
    if request.url.path == "/gone":
        return httpx.Response(404, content=iter([b"no"]))
    return httpx.Response(200, content=iter([b"final"]), headers={"ETag": '"f"'})


def test_followed_redirects_end_where_the_eager_read_ended(tmp_path: Path) -> None:
    """Control for following redirects by hand: the final response, its URL, and the
    redirected flag of a non-200 reached through one are what httpx's own follow gave."""
    client = httpx.Client(transport=httpx.MockTransport(_redirecting), follow_redirects=True)
    fetcher = Fetcher(_settings(tmp_path), client=client)

    eager = client.request("GET", "https://hop.example/a")
    result = fetcher.get("https://hop.example/a")
    assert (result.status_code, result.content, result.final_url) == (
        200, eager.content, str(eager.url)
    )
    assert result.final_url == "https://other.example/final"

    eager_gone = client.request("GET", "https://hop.example/b")
    with pytest.raises(FetchFailure) as info:
        fetcher.get("https://hop.example/b")
    assert (info.value.status_code, info.value.redirected, info.value.final_url) == (
        eager_gone.status_code, bool(eager_gone.history), str(eager_gone.url)
    )


def test_a_redirect_loop_is_cut_where_httpx_cut_it(tmp_path: Path) -> None:
    """Control: `max_redirects` hops are followed, then `TooManyRedirects`, unretried."""
    calls: list[int] = []

    def counting(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return _redirecting(request)

    client = httpx.Client(
        transport=httpx.MockTransport(counting), follow_redirects=True, max_redirects=3
    )
    with pytest.raises(httpx.TooManyRedirects):
        client.request("GET", "https://hop.example/loop")
    eager_calls = len(calls)
    calls.clear()
    with pytest.raises(FetchFailure, match="request error") as info:
        Fetcher(_settings(tmp_path), client=client).get("https://hop.example/loop")
    assert info.value.status_code is None
    assert len(calls) == eager_calls == 4


def test_a_client_that_does_not_follow_redirects_still_does_not(tmp_path: Path) -> None:
    """Control: an injected client with `follow_redirects=False` gets the 3xx as a failure."""
    client = httpx.Client(transport=httpx.MockTransport(_redirecting))
    with pytest.raises(FetchFailure) as info:
        Fetcher(_settings(tmp_path), client=client).get("https://hop.example/a")
    assert (info.value.status_code, info.value.redirected) == (301, False)


def test_the_default_fetch_deadline_admits_three_honoured_retry_afters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T192b. A host answering `429 Retry-After: 60` on every attempt must still be reported as
    `HTTP 429 after 3 attempts` — ERROR, counted by the throttle ledger — under the DEFAULT
    deadline. A default of two such pauses cancelled the third attempt, and the board read as a
    transport-shaped UNREACHABLE instead."""
    clock = _FakeTime()
    monkeypatch.setattr(politeness, "time", clock)
    monkeypatch.setattr(time, "sleep", clock.sleep)  # tenacity's backoff sleeps through `time`
    calls: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        clock.advance(1.0)  # what answering costs, on the fake clock
        return httpx.Response(429, headers={"Retry-After": "60"})

    settings = Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=3)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(FetchFailure, match="HTTP 429 after 3 attempts") as info:
        Fetcher(settings, client=client).get("https://throttled.example/x")
    assert info.value.status_code == 429
    assert calls == [1, 1, 1]


@contextmanager
def _local_server(respond: Callable[[socket.socket], None]) -> Iterator[str]:
    """A one-connection HTTP server on a real socket: httpx honours its per-request `timeout`
    only in the network layer, which an in-memory transport never reaches."""
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            try:
                respond(conn)
            except OSError:
                pass  # the client hung up at its deadline

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/x"
    finally:
        listener.close()
        thread.join(timeout=10)


def _stall_headers(conn: socket.socket) -> None:
    conn.sendall(b"HTTP/1.1 200 OK\r\n")  # the status line, then silence mid-headers
    time.sleep(3.0)


def test_stalled_headers_end_at_the_fetch_deadline(tmp_path: Path) -> None:
    """T205. The HEADER phase of a streamed send was bounded only by httpx's per-operation
    timeout (30s here), so a host that went silent mid-headers held the request past the
    deadline the body read enforces. A 3s stall against a 0.5s deadline."""
    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 0.5})
    fetcher = Fetcher(settings, client=httpx.Client(timeout=30.0, trust_env=False))
    with _local_server(_stall_headers) as url:
        started = time.monotonic()
        with pytest.raises(FetchFailure, match=r"fetch deadline 0\.5s exceeded") as info:
            fetcher.get(url)
        elapsed = time.monotonic() - started
    assert elapsed < 2.0, elapsed
    assert info.value.status_code is None
    # Raised off the clamped timeout itself, not by the next attempt after a retry backoff.
    assert isinstance(info.value.__context__, httpx.ReadTimeout)


def test_stalled_headers_end_at_the_board_deadline(tmp_path: Path) -> None:
    """T205. The board's instant bounds the header phase too: `min(request, board)`."""
    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 30.0})
    fetcher = Fetcher(settings, client=httpx.Client(timeout=30.0, trust_env=False))
    with _local_server(_stall_headers) as url:
        started = time.monotonic()
        with fetcher.under_deadline(started + 0.3, 0.3):
            with pytest.raises(FetchFailure, match=r"board deadline 0\.3s exceeded"):
                fetcher.get(url)
        elapsed = time.monotonic() - started
    assert elapsed < 2.0, elapsed


def test_a_fast_response_over_a_socket_is_unaffected_by_the_header_bound(tmp_path: Path) -> None:
    """Control for T205: a response that arrives in time is returned as before."""

    def answer(conn: socket.socket) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nETag: \"v\"\r\nContent-Length: 2\r\n\r\nok")

    fetcher = Fetcher(_settings(tmp_path), client=httpx.Client(timeout=30.0, trust_env=False))
    with _local_server(answer) as url:
        result = fetcher.get(url)
    assert (result.status_code, result.content, result.observed_validators) == (
        200, b"ok", ResponseValidators(etag='"v"', last_modified=None)
    )


def test_each_send_carries_a_timeout_no_longer_than_the_deadline(tmp_path: Path) -> None:
    """T205. The per-request timeout is `min(client per-operation timeout, seconds left)` for
    every operation; an in-memory transport (a body already consumed) is otherwise unaffected."""
    seen: list[dict[str, float | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.extensions["timeout"]))
        return httpx.Response(200, content=b"ok")

    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 5.0})
    client = httpx.Client(transport=httpx.MockTransport(handler), timeout=30.0)
    assert Fetcher(settings, client=client).get("https://mem.example/x").content == b"ok"
    assert set(seen[0]) == {"connect", "read", "write", "pool"}
    assert all(v is not None and 0 < v <= 5.0 for v in seen[0].values()), seen

    short = httpx.Client(transport=httpx.MockTransport(handler), timeout=2.0)
    Fetcher(settings, client=short).get("https://mem.example/x")
    assert seen[1] == {"connect": 2.0, "read": 2.0, "write": 2.0, "pool": 2.0}


# --- T209: a TRICKLE is bounded by the deadline-aware network backend -------------------------
#
# These tests use the `Fetcher`'s OWN client (no injected one), because the bound lives in the
# transport it builds. `pacing=HostPacing()` keeps 127.0.0.1 off the process-wide pacing clock.


def _drip(conn: socket.socket, head: bytes, every: float, seconds: float = 4.0) -> None:
    conn.sendall(head)
    for _ in range(int(seconds / every)):
        time.sleep(every)
        conn.sendall(b"x")


def _trickle_headers(conn: socket.socket) -> None:
    # The status line, then ONE header byte every 0.1s: each `recv` returns, so no per-operation
    # timeout of any size ever fires (T205's measurement: 4.17s past a 0.5s deadline).
    _drip(conn, b"HTTP/1.1 200 OK\r\nX-Slow: ", every=0.1)


def _assert_the_backend_fired(failure: FetchFailure) -> None:
    # Not a retry's next-attempt check, and not the clamped per-request timeout: the
    # transport's `httpx.TimeoutException` raised off the backend's own `DeadlineExceeded`.
    context = failure.__context__
    assert isinstance(context, httpx.TimeoutException), repr(context)
    assert isinstance(context.__cause__, politeness.DeadlineExceeded), repr(context.__cause__)


def test_a_header_trickle_ends_at_the_fetch_deadline(tmp_path: Path) -> None:
    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 0.5})
    fetcher = Fetcher(settings, pacing=politeness.HostPacing())
    with _local_server(_trickle_headers) as url:
        started = time.monotonic()
        with pytest.raises(FetchFailure, match=r"fetch deadline 0\.5s exceeded") as info:
            fetcher.get(url)
        elapsed = time.monotonic() - started
    assert elapsed < 1.5, elapsed
    assert info.value.status_code is None
    _assert_the_backend_fired(info.value)


def test_a_header_trickle_ends_at_the_board_deadline(tmp_path: Path) -> None:
    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 30.0})
    fetcher = Fetcher(settings, pacing=politeness.HostPacing())
    with _local_server(_trickle_headers) as url:
        started = time.monotonic()
        with fetcher.under_deadline(started + 0.3, 0.3) as clock:
            with pytest.raises(FetchFailure, match=r"board deadline 0\.3s exceeded") as info:
                fetcher.get(url)
        elapsed = time.monotonic() - started
    assert elapsed < 1.5, elapsed
    assert info.value.status_code is None
    _assert_the_backend_fired(info.value)
    assert clock.tripped  # T228: set on the backend's clamp too, not only on a refused start


def test_a_body_trickle_ends_at_the_deadline_not_at_the_next_byte(tmp_path: Path) -> None:
    """Headers and the first body byte at once, then the next byte WITHHELD past any bound.
    `_read_body`'s per-chunk check runs only when a chunk arrives, so it can never fire again
    (a host pacing its bytes 29s apart runs 29s over it). No race is left: the read ends at the
    deadline on a timeout, and the backend's clamp is the binding one, because it re-reads the
    time left AFTER the per-request timeout (T205) was computed from it."""

    def answer(conn: socket.socket) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 40\r\n\r\nx")
        time.sleep(3.0)

    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 0.5})
    fetcher = Fetcher(settings, pacing=politeness.HostPacing())
    with _local_server(answer) as url:
        started = time.monotonic()
        with pytest.raises(FetchFailure, match=r"fetch deadline 0\.5s exceeded") as info:
            fetcher.get(url)
        elapsed = time.monotonic() - started
    assert elapsed < 1.5, elapsed
    _assert_the_backend_fired(info.value)


def test_a_reused_pooled_connection_obeys_the_deadline_of_the_request_using_it(
    tmp_path: Path,
) -> None:
    """One fast request, then a trickling one on the SAME keep-alive connection: the pool hands
    back a stream opened under the first request, and it must read the second one's deadline."""
    second_arrived = threading.Event()

    def answer(conn: socket.socket) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        if conn.recv(65536):  # the second request, on this same connection
            second_arrived.set()
            _trickle_headers(conn)

    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 0.5})
    fetcher = Fetcher(settings, pacing=politeness.HostPacing())
    with _local_server(answer) as url:
        assert fetcher.get(url).content == b"ok"
        started = time.monotonic()
        with pytest.raises(FetchFailure, match=r"fetch deadline 0\.5s exceeded") as info:
            fetcher.get(url)
        elapsed = time.monotonic() - started
    assert second_arrived.is_set()  # reused, not a fresh connection the server never accepted
    # The pacing sleep (0.25s) sits inside `get` but before the deadline's clock starts.
    assert elapsed < 1.75, elapsed
    _assert_the_backend_fired(info.value)


def test_a_fast_response_over_the_fetchers_own_transport_is_unchanged(tmp_path: Path) -> None:
    """Control for T209: the default client, real socket, a response that arrives in time."""

    def answer(conn: socket.socket) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nETag: \"v\"\r\nContent-Length: 2\r\n\r\nok")

    fetcher = Fetcher(_settings(tmp_path), pacing=politeness.HostPacing())
    with _local_server(answer) as url:
        result = fetcher.get(url)
    assert (result.status_code, result.content, result.observed_validators) == (
        200, b"ok", ResponseValidators(etag='"v"', last_modified=None)
    )


def test_the_lane_fetcher_gets_the_deadline_transport_too(tmp_path: Path) -> None:
    """T209: the lane stage's client is built by `Fetcher` (`user_agent=`), not beside it, so a
    lane host that trickles is bounded exactly like a board host."""
    from boardwatch.pipeline.runner import _lane_fetcher

    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 0.5})
    fetcher = _lane_fetcher(settings)
    with _local_server(_trickle_headers) as url:
        started = time.monotonic()
        with pytest.raises(FetchFailure, match=r"fetch deadline 0\.5s exceeded") as info:
            fetcher.get(url)
        elapsed = time.monotonic() - started
    assert elapsed < 1.5, elapsed
    _assert_the_backend_fired(info.value)


def test_a_reused_connection_does_not_keep_the_deadline_of_the_request_that_opened_it(
    tmp_path: Path,
) -> None:
    """The other half of reuse: a fast request AFTER the first request's deadline has passed,
    on the same connection, succeeds. A stream that captured its opener's deadline fails it."""
    second_arrived = threading.Event()

    def answer(conn: socket.socket) -> None:
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        if conn.recv(65536):
            second_arrived.set()
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nok2")

    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 0.5})
    fetcher = Fetcher(settings, pacing=politeness.HostPacing())
    with _local_server(answer) as url:
        assert fetcher.get(url).content == b"ok"
        time.sleep(0.6)  # past the first request's deadline
        assert fetcher.get(url).content == b"ok2"
    assert second_arrived.is_set()


def _read_slowly(conn: socket.socket) -> None:
    # Reads the request 256 KiB every 0.2s for 8s and never answers: every `send()` makes
    # progress, so a socket timeout re-armed on each partial send never fires. Smaller reads
    # do not reopen macOS loopback's window often enough, and the send stalls on its own.
    for _ in range(40):
        time.sleep(0.2)
        if not conn.recv(256 * 1024):
            return


# Loopback buffers take a few MiB in one `send()`; 8s of those reads drain about 10 MiB more.
_LARGE_BODY = {"blob": "x" * 16 * 1024 * 1024}


def test_a_slowly_read_request_body_ends_at_the_fetch_deadline(tmp_path: Path) -> None:
    """T209 round 2. httpcore's `write` loops `send()` and re-arms the timeout per partial send,
    so one clamped `write` call let a slow reader hold the worker past the deadline. The wrapper
    writes bounded slices, each clamped to what is left.

    The deadline also covers building the request, which encodes 16 MiB of JSON. At 0.5s a
    starved Mac spent all of it there and failed before sending a byte (T500), so it is 2s. The
    one-call write outlasts the reader's 8s, so the 5s bound sits 3s from both outcomes."""
    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 2.0})
    fetcher = Fetcher(settings, pacing=politeness.HostPacing())
    with _local_server(_read_slowly) as url:
        started = time.monotonic()
        with pytest.raises(FetchFailure, match=r"fetch deadline 2s exceeded") as info:
            fetcher.post_json(url, _LARGE_BODY)
        elapsed = time.monotonic() - started
    assert elapsed < 5.0, elapsed
    assert info.value.status_code is None
    _assert_the_backend_fired(info.value)


def test_a_small_post_over_the_fetchers_own_transport_is_unchanged(tmp_path: Path) -> None:
    """Control for the sliced write: a small body, answered at once."""

    def answer(conn: socket.socket) -> None:
        # Drain the body before answering: httpcore writes it after the headers, so the first
        # `recv` often holds only the headers, and a socket closed with unread data is reset.
        # Windows discards the client's unread response on that reset, and each retry then
        # waits in a backlog nothing accepts (T251). Bounded, as the first recv may hold it all.
        conn.settimeout(0.5)
        try:
            conn.recv(65536)
        except TimeoutError:
            pass
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

    fetcher = Fetcher(_settings(tmp_path), pacing=politeness.HostPacing())
    with _local_server(answer) as url:
        result = fetcher.post_json(url, {"limit": 20})
    assert (result.status_code, result.content) == (200, b"ok")


def test_a_large_post_to_a_fast_reader_arrives_whole(tmp_path: Path) -> None:
    """Control for the sliced write: the whole body is sent and the answer comes back."""
    received = bytearray()

    def answer(conn: socket.socket) -> None:
        # `_local_server` already consumed the first recv; read on to the JSON's closing brace.
        while not received.endswith(b'"}'):
            chunk = conn.recv(1024 * 1024)
            if not chunk:
                return
            received.extend(chunk)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

    settings = _settings(tmp_path).model_copy(update={"fetch_deadline_seconds": 5.0})
    fetcher = Fetcher(settings, pacing=politeness.HostPacing())
    with _local_server(answer) as url:
        result = fetcher.post_json(url, _LARGE_BODY)
    assert (result.status_code, result.content) == (200, b"ok")
    assert received.endswith(b"x" * 65536 + b'"}')


# --- T226: the CONNECT phase is clamped too — once per resolved address, and DNS on a thread ---
#
# Never real DNS or a real black hole: the resolver is `socket.getaddrinfo` patched per test, and
# an "unreachable" address is `socket.socket.connect` patched to hang for exactly the timeout the
# socket was given — which is what a black-holed SYN does, without depending on the network.

_BLACK_HOLES = ("192.0.2.1", "192.0.2.2", "192.0.2.3")  # TEST-NET-1


def _tcp(address: str, port: int) -> tuple[Any, ...]:
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))


@contextmanager
def _network(
    patch: pytest.MonkeyPatch,
    names: dict[str, Callable[[int], list[tuple[Any, ...]]]],
    hang: Callable[[float], None] = time.sleep,
) -> Iterator[None]:
    """Resolve each name in `names` through its fake; every connect to a `_BLACK_HOLES` address
    `hang`s for the socket's own timeout. Anything else goes to the real resolver (numeric only)."""
    real_resolve, real_connect = socket.getaddrinfo, socket.socket.connect

    def resolve(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        fake = names.get(host)
        return fake(int(port)) if fake else real_resolve(host, port, *args, **kwargs)

    def connect(self: socket.socket, address: Any) -> None:
        if address[0] in _BLACK_HOLES:
            timeout = self.gettimeout()
            assert timeout is not None, "a black hole with no timeout would hang the suite"
            hang(timeout)
            raise TimeoutError("timed out")
        real_connect(self, address)

    patch.setattr(socket, "getaddrinfo", resolve)
    patch.setattr(socket.socket, "connect", connect)
    yield


def _answer_ok(conn: socket.socket) -> None:
    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")


def test_three_black_holed_addresses_end_at_the_fetch_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T226. `socket.create_connection` applies ONE timeout to EACH resolved address in turn, so
    handing it the time left once let n black holes hold the call (n-1)×left past the deadline
    (review F2 probe: 3.00s against 1.0s). Each attempt now re-reads what is left.

    On `politeness`'s fake clock (T227): a black hole advances it by exactly the timeout its
    socket was given and nothing waits, so the attempts' total is read off, not inferred from
    wall time with a margin a loaded run could eat. A 10s deadline then costs no wall time; it
    is only how long the real resolver thread, which answers at once, is given to do so."""
    clock = _FakeTime()
    monkeypatch.setattr(politeness, "time", clock)
    settings = _settings(tmp_path, retries=1).model_copy(update={"fetch_deadline_seconds": 10.0})
    fetcher = Fetcher(settings, pacing=politeness.HostPacing())
    names = {"many.invalid": lambda port: [_tcp(a, port) for a in _BLACK_HOLES]}
    with _network(monkeypatch, names, hang=clock.advance):
        with pytest.raises(FetchFailure, match=r"fetch deadline 10s exceeded") as info:
            fetcher.get("http://many.invalid/")
    assert clock.now == 10.0, clock.now
    _assert_the_backend_fired(info.value)


def test_a_dead_host_costs_ten_seconds_an_address_and_a_slow_answer_keeps_thirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T442. A hosting company's outage left each of its sites' three addresses answering nothing,
    and one ask of one posting cost 90 s. The time to ANSWER is a different limit and stays."""
    clock = _FakeTime()
    monkeypatch.setattr(politeness, "time", clock)
    settings = _settings(tmp_path, retries=1).model_copy(update={"fetch_deadline_seconds": 240.0})
    fetcher = Fetcher(settings, pacing=politeness.HostPacing())
    names = {"many.invalid": lambda port: [_tcp(a, port) for a in _BLACK_HOLES]}
    waits: list[float] = []

    def hang(timeout: float) -> None:
        waits.append(timeout)
        clock.advance(timeout)

    with _network(monkeypatch, names, hang=hang):
        with pytest.raises(FetchFailure):
            fetcher.get("http://many.invalid/")
    assert waits == [10.0, 10.0, 10.0]
    assert fetcher._client.timeout.read == 30.0


@_coarse_windows_clock
def test_a_reachable_address_behind_a_black_hole_still_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control for T226: an attempt that times out on the CALLER's own connect timeout (0.3s,
    well inside a 5s deadline) moves on to the next address, as `create_connection` did."""
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    names = {"two.invalid": lambda p: [_tcp(_BLACK_HOLES[0], p), _tcp("127.0.0.1", p)]}
    politeness._REQUEST_DEADLINE.at = time.monotonic() + 5.0
    try:
        with _network(monkeypatch, names):
            started = time.monotonic()
            stream = politeness._DeadlineBackend().connect_tcp("two.invalid", port, timeout=0.3)
            elapsed = time.monotonic() - started
        assert stream.get_extra_info("server_addr") == ("127.0.0.1", port)
        stream.close()
    finally:
        del politeness._REQUEST_DEADLINE.at
        listener.close()
    assert 0.3 <= elapsed < 2.0, elapsed


def test_a_listener_on_loopback_still_connects_through_the_resolver_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control for T226: a name resolving to one reachable address answers as before."""
    fetcher = Fetcher(_settings(tmp_path), pacing=politeness.HostPacing())
    with _local_server(_answer_ok) as url:
        port = int(url.rsplit(":", 1)[1].split("/")[0])
        with _network(monkeypatch, {"loop.invalid": lambda p: [_tcp("127.0.0.1", p)]}):
            result = fetcher.get(f"http://loop.invalid:{port}/x")
    assert (result.status_code, result.content) == (200, b"ok")


def test_every_address_refused_raises_the_connect_error_httpcore_raised() -> None:
    """Control for T226: all-fail is the same `httpcore.ConnectError` `SyncBackend` raised."""
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()  # nothing listens here now: refused
    with pytest.raises(httpcore.ConnectError) as info:
        politeness._DeadlineBackend().connect_tcp("127.0.0.1", port, timeout=5.0)
    assert isinstance(info.value.__cause__, ConnectionRefusedError), repr(info.value.__cause__)


def test_a_resolver_that_hangs_ends_at_the_fetch_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T226. `getaddrinfo` ignores every socket timeout (review F2 probe: 3.02s against 1.0s). It
    now runs on a worker thread joined for only the time left; the resolver call itself cannot
    be cancelled, so that thread finishes in the background.

    Pinned by ORDER, not elapsed time (T227): the resolver answers only once the test lets it,
    so a request that ended with it still unanswered waited for nothing, however loaded the run."""
    release = threading.Event()
    answered: list[int] = []

    def slow(port: int) -> list[tuple[Any, ...]]:
        release.wait(10.0)  # a watchdog only, for code that waits on the resolver
        answered.append(port)
        return [_tcp("127.0.0.1", port)]

    settings = _settings(tmp_path, retries=1).model_copy(update={"fetch_deadline_seconds": 1.0})
    fetcher = Fetcher(settings, pacing=politeness.HostPacing())
    try:
        with _network(monkeypatch, {"slow-dns.invalid": slow}):
            with pytest.raises(FetchFailure) as info:
                fetcher.get("http://slow-dns.invalid:9/x")
            assert answered == [], "the request waited for the resolver to answer"
    finally:
        release.set()
        for thread in _resolver_threads({"slow-dns.invalid"}):
            thread.join(10.0)
    info.match(r"fetch deadline 1(\.0)?s exceeded")
    _assert_the_backend_fired(info.value)


def test_a_hundred_fast_connects_leave_no_resolver_thread_behind() -> None:
    """Control for T226: a resolver thread that answers in time is joined, not leaked."""
    listener = socket.create_server(("127.0.0.1", 0), backlog=128)
    port = listener.getsockname()[1]
    accepted: list[socket.socket] = []

    def accept() -> None:
        for _ in range(100):
            accepted.append(listener.accept()[0])

    acceptor = threading.Thread(target=accept, daemon=True)
    acceptor.start()
    # By identity, not by count: an earlier test's abandoned resolver may end in the meantime.
    before = set(threading.enumerate())
    backend = politeness._DeadlineBackend()
    politeness._REQUEST_DEADLINE.at = time.monotonic() + 30.0
    try:
        for _ in range(100):
            backend.connect_tcp("127.0.0.1", port, timeout=5.0).close()
    finally:
        del politeness._REQUEST_DEADLINE.at
    left_behind = set(threading.enumerate()) - before
    acceptor.join(timeout=10)
    for conn in accepted:
        conn.close()
    listener.close()
    assert len(accepted) == 100
    assert not left_behind, left_behind


# --- T227: an unanswered resolver is bounded — one lookup per (host, port), a cap on them all ---
#
# A resolver that answers nothing held one abandoned thread per ATTEMPT (T226). These tests hold
# every lookup on an Event the test itself sets, so every resolver thread started during a test
# is still alive when it is counted, and no count depends on how fast anything ran.


def _resolver_threads(hosts: set[str]) -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.removeprefix("resolve ") in hosts]


@contextmanager
def _unanswered(patch: pytest.MonkeyPatch, hosts: set[str]) -> Iterator[list[int]]:
    """Every name in `hosts` resolves only when the block exits; yields one entry per lookup the
    resolver was asked for. On exit it answers (a gaierror) and every thread it held is joined,
    so no lookup outlives the test that started it. It first waits out any lookup another test
    left running: the registry is process-wide, and these tests count against its cap."""
    for lookup in list(politeness._LOOKUPS.values()):
        lookup.thread.join(10.0)
    assert not politeness._LOOKUPS, politeness._LOOKUPS
    release = threading.Event()
    asked: list[int] = []

    def hang(port: int) -> list[tuple[Any, ...]]:
        asked.append(port)
        release.wait(10.0)  # a watchdog only: the `finally` below is what releases it
        raise socket.gaierror(socket.EAI_NONAME, "no answer")

    try:
        with _network(patch, dict.fromkeys(hosts, hang)):
            yield asked
    finally:
        release.set()
        for thread in _resolver_threads(hosts):
            thread.join(10.0)


def _connect_concurrently(hosts: list[str], timeout: float) -> list[BaseException]:
    """One `_DeadlineBackend.connect_tcp` per entry of `hosts`, all at once; what each raised."""
    backend = politeness._DeadlineBackend()
    raised: list[BaseException] = []

    def connect(host: str) -> None:
        try:
            backend.connect_tcp(host, 443, timeout=timeout).close()
        except Exception as exc:
            raised.append(exc)

    callers = [threading.Thread(target=connect, args=(host,)) for host in hosts]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(10.0)
    assert not any(caller.is_alive() for caller in callers), "a caller outlived its own timeout"
    return raised


def test_fifty_connects_to_one_unanswered_host_share_one_resolver_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T227. Each caller used to start its own lookup, so a host the resolver never answers left
    one thread per attempt. A caller for a (host, port) already being looked up now waits on that
    lookup, within its own timeout, instead of starting another."""
    with _unanswered(monkeypatch, {"one.invalid"}) as asked:
        raised = _connect_concurrently(["one.invalid"] * 50, timeout=0.3)
        alive = _resolver_threads({"one.invalid"})
        assert len(alive) == 1, len(alive)
        assert len(asked) == 1, len(asked)
    assert len(raised) == 50
    assert all(type(exc) is httpcore.ConnectTimeout for exc in raised), raised


def test_connects_to_more_unanswered_hosts_than_the_cap_start_only_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T227. One lookup per (host, port) still grows with the number of hosts. At most 64 run in
    the process at once; a caller over that is refused at once, typed, without a thread."""
    hosts = {f"cap{i}.invalid" for i in range(81)}
    with _unanswered(monkeypatch, hosts) as asked:
        raised = _connect_concurrently(sorted(hosts - {"cap80.invalid"}), timeout=0.3)
        alive = _resolver_threads(hosts)
        assert len(alive) == 64, len(alive)
        assert len(asked) == 64, len(asked)
        refused = [exc for exc in raised if isinstance(exc, politeness.ResolverSaturated)]
        assert len(refused) == 16, raised
        assert sum(type(exc) is httpcore.ConnectTimeout for exc in raised) == 64, raised

        # Refused at ONCE: a caller that waited would take its whole 30s here.
        started = time.monotonic()
        with pytest.raises(politeness.ResolverSaturated):
            politeness._DeadlineBackend().connect_tcp("cap80.invalid", 443, timeout=30.0)
        assert time.monotonic() - started < 5.0
        assert len(asked) == 64, len(asked)

    # The drain: once the held lookups end, the cap has room again.
    listener = socket.create_server(("127.0.0.1", 0))
    try:
        politeness._DeadlineBackend().connect_tcp(
            "127.0.0.1", listener.getsockname()[1], timeout=5.0
        ).close()
    finally:
        listener.close()


def test_a_saturated_resolver_fails_the_request_without_naming_or_tripping_a_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T227. The refusal is a `ConnectError`, not a `DeadlineExceeded`: neither clock ran out, so
    the request must not be reported as either deadline, and the board's clock must not read as
    having ended it (T228) — it would record the board `board deadline exceeded` early."""
    monkeypatch.setattr(politeness, "_MAX_LOOKUPS", 1)
    settings = _settings(tmp_path, retries=1).model_copy(update={"fetch_deadline_seconds": 30.0})
    fetcher = Fetcher(settings, pacing=politeness.HostPacing())
    with _unanswered(monkeypatch, {"held.invalid", "refused.invalid"}) as asked:
        _connect_concurrently(["held.invalid"], timeout=0.3)  # holds the one slot
        with fetcher.under_deadline(time.monotonic() + 2.0, 2.0) as clock:
            with pytest.raises(FetchFailure) as info:
                fetcher.get("http://refused.invalid/x")
        assert len(asked) == 1, len(asked)
    assert "deadline" not in str(info.value), str(info.value)
    assert info.value.status_code is None
    assert not clock.tripped
    cause = info.value.__cause__
    assert isinstance(cause, httpx.ConnectError), repr(cause)
    assert isinstance(cause.__cause__, politeness.ResolverSaturated), repr(cause.__cause__)


def test_a_link_local_address_is_connected_on_its_own_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T227. Each attempt hands httpcore the numeric address, which `create_connection` resolves
    again — and an IPv6 address string carries no zone, so a link-local `fe80::` address came
    back with scope 0, which is no interface. The socket must be connected on the scope the
    resolver answered with."""
    real_resolve = socket.getaddrinfo
    connected: list[Any] = []

    def resolve(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "scoped.invalid":
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1", int(port), 0, 5))]
        return real_resolve(host, port, *args, **kwargs)  # numeric only: parsed, no DNS

    def connect(self: socket.socket, address: Any) -> None:
        connected.append(address)  # records the sockaddr, connects nowhere

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", connect)
    politeness._DeadlineBackend().connect_tcp("scoped.invalid", 8080, timeout=5.0).close()
    assert connected == [("fe80::1", 8080, 0, 5)], connected


def test_a_global_ipv6_address_is_connected_without_a_zone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control for T227 (Codex r1): only a LINK-LOCAL address carries its scope across. macOS's
    `getaddrinfo` answers a global address with the scope it was asked for too, and that address
    must be handed over bare, exactly as before T227."""
    real_resolve = socket.getaddrinfo
    connected: list[Any] = []

    def resolve(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "global.invalid":
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", int(port), 0, 5))]
        return real_resolve(host, port, *args, **kwargs)  # numeric only: parsed, no DNS

    def connect(self: socket.socket, address: Any) -> None:
        connected.append(address)  # records the sockaddr, connects nowhere

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", connect)
    politeness._DeadlineBackend().connect_tcp("global.invalid", 8080, timeout=5.0).close()
    assert connected == [("2001:db8::1", 8080, 0, 0)], connected


def test_tls_is_offered_the_origin_name_not_the_address_connected_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control for T227: the address each attempt connects to is the TCP layer's alone; the TLS
    handshake is still offered the request's own host name."""
    offered: list[str | None] = []

    def wrap_socket(
        self: ssl.SSLContext, sock: socket.socket, *args: Any, server_hostname: str | None = None,
        **kwargs: Any,
    ) -> ssl.SSLSocket:
        offered.append(server_hostname)
        raise ssl.SSLError("stopped before the handshake")

    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_socket)
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    fetcher = Fetcher(_settings(tmp_path, retries=1), pacing=politeness.HostPacing())
    try:
        with _network(monkeypatch, {"tls.invalid": lambda p: [_tcp("127.0.0.1", p)]}):
            with pytest.raises(FetchFailure):
                fetcher.get(f"https://tls.invalid:{port}/x")
    finally:
        listener.close()
    assert offered == ["tls.invalid"], offered


@pytest.mark.parametrize("status", [429, 503])
def test_over_cap_retry_after_preserves_observed_status(tmp_path: Path, status: int) -> None:
    with respx.mock:
        respx.get("https://slow.example/x").mock(
            return_value=httpx.Response(status, headers={"Retry-After": "3600"})
        )
        with pytest.raises(FetchFailure) as caught:
            _fetcher(tmp_path).get("https://slow.example/x")
    assert caught.value.status_code is None
    assert caught.value.observed_status == status


def test_transport_failure_has_no_observed_status(tmp_path: Path) -> None:
    with respx.mock:
        respx.get("https://down.example/x").mock(side_effect=httpx.ConnectError("offline"))
        with pytest.raises(FetchFailure) as caught:
            _fetcher(tmp_path, retries=1).get("https://down.example/x")
    assert caught.value.observed_status is None
