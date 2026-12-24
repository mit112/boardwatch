"""T340 slice 2 end to end: an armed SmartRecruiters board sweeps, then lists windows, then sweeps.

Each run's `started_at` is pinned (the clock `insert_run` reads), because the night a run belongs to
is the UTC date of its own start. One host route records every request, so the tests read what was
actually sent: the URL (with or without `releasedAfter`) and whether a validator rode on it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import Engine, insert, select, update

from boardwatch.core.settings import Settings
from boardwatch.rank.listing_gate import LISTING_GATE_OFF_KEY
from boardwatch.scan import coordinator
from boardwatch.scan.coordinator import ScanSummary, run_scan
from boardwatch.scan.resume import ScanResumeRefusedError
from boardwatch.scan.sweep import sweep_slots
from boardwatch.store import queries, tables
from boardwatch.store.coverage_queries import load_board_coverage

BASE = "https://api.smartrecruiters.com/v1/companies/{slug}/postings"
DETAIL = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "smartrecruiters"
                     / "detail_normal.json").read_text())
pytestmark = pytest.mark.usefixtures("no_real_sleep")


def _list_url(slug: str) -> str:
    return BASE.format(slug=slug) + "?limit=100&offset=0"


@dataclass
class _Board:
    """What one board lists tonight: in full, and inside any window."""

    full: list[str]
    window: list[str] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)  # listed, and its detail answers 404


@dataclass(frozen=True)
class _Sent:
    url: str
    validated: bool


def _entry(pid: str) -> dict[str, Any]:
    return {"id": pid, "name": f"Job {pid}", "company": {"identifier": "x"},
            "location": {"city": "Austin", "country": "us", "remote": False, "hybrid": False}}


@contextmanager
def _host(boards: dict[str, _Board]) -> Iterator[list[_Sent]]:
    sent: list[_Sent] = []

    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "?" in url:
            sent.append(_Sent(url, "if-none-match" in request.headers))
            slug = request.url.path.split("/")[3]
            ids = boards[slug].window if "releasedAfter" in url else boards[slug].full
            return httpx.Response(
                200, json={"totalFound": len(ids), "content": [_entry(i) for i in ids]},
                headers={"ETag": '"v2"'},
            )
        pid = request.url.path.rsplit("/", 1)[-1]
        if pid in boards[request.url.path.split("/")[3]].gone:
            return httpx.Response(404)
        return httpx.Response(200, json={**DETAIL, "id": pid, "name": f"Job {pid}"})

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="api.smartrecruiters.com").mock(side_effect=respond)
        yield sent


def _settings(tmp_path: Path, armed: tuple[str, ...] = ("smartrecruiters",)) -> Settings:
    return Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1, scan_workers=1,
                    head_scan_providers=armed)


def _company(engine: Engine, slug: str) -> int:
    with engine.begin() as conn:
        return int(conn.execute(insert(tables.companies).values(
            name=slug, provider="smartrecruiters", slug=slug, source="user", watched=True,
        )).inserted_primary_key[0])


def _night_on_slot(slot: int) -> date:
    """The first date from 2026-12-10 whose night is `slot` of 7 (`scan/sweep.night_of`)."""
    day = date(2026, 12, 10)
    while day.toordinal() % 7 != slot:
        day += timedelta(days=1)
    return day


def _at(day: date, hour: int = 10) -> datetime:
    return datetime.combine(day, time(hour))


def _fresh_validator(engine: Engine, slug: str, at: datetime) -> None:
    """A cached ETag the scan would send to an unarmed board (T355's key for the gate off)."""
    with engine.begin() as conn:
        conn.execute(tables.http_cache.delete())
        conn.execute(insert(tables.http_cache).values(
            url=_list_url(slug), etag='"v1"', fetched_at=at, status=200,
            gate_key=LISTING_GATE_OFF_KEY,
        ))


def _scan(engine: Engine, settings: Settings, monkeypatch: pytest.MonkeyPatch, started: datetime,
          boards: dict[str, _Board]) -> tuple[ScanSummary, list[_Sent]]:
    monkeypatch.setattr(queries, "utcnow", lambda: started)
    for slug in boards:
        _fresh_validator(engine, slug, started)
    with _host(boards) as sent:
        summary = run_scan(engine, settings, finish=False)
    return summary, sent


def _window_row(engine: Engine, company: int) -> tuple[Any, ...] | None:
    with engine.connect() as conn:
        row = conn.execute(select(
            tables.board_windows.c.board_url, tables.board_windows.c.gate_key,
            tables.board_windows.c.released_through, tables.board_windows.c.swept_through,
        ).where(tables.board_windows.c.company_id == company)).first()
    return None if row is None else tuple(row)


def _last_scan(engine: Engine, company: int) -> Any:
    with engine.connect() as conn:
        return conn.execute(select(tables.board_scans).where(
            tables.board_scans.c.company_id == company
        ).order_by(tables.board_scans.c.id.desc())).first()


def _misses(engine: Engine) -> dict[str, tuple[str, int]]:
    with engine.connect() as conn:
        rows = conn.execute(select(tables.postings.c.provider_posting_id, tables.postings.c.status,
                                   tables.postings.c.consecutive_missing)).all()
    return {r.provider_posting_id: (r.status, r.consecutive_missing) for r in rows}


def test_an_armed_board_sweeps_lists_a_window_then_sweeps_on_its_night(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = _company(engine, "acme")
    sweep_night = _night_on_slot(sweep_slots([(acme, 1)], 7)[acme])
    first, window, sweep = (_at(sweep_night - timedelta(days=d)) for d in (2, 1, 0))
    settings = _settings(tmp_path)

    # First visit: no row yet, so in full, and with no validator although a fresh one is cached.
    summary, sent = _scan(engine, settings, monkeypatch, first, {"acme": _Board(["a", "b"])})
    assert sent == [_Sent(_list_url("acme"), validated=False)]
    assert summary.complete == 1
    assert _window_row(engine, acme) == (_list_url("acme"), LISTING_GATE_OFF_KEY, first, first)

    # An off night: only what was released since a day before the last drained listing.
    summary, sent = _scan(engine, settings, monkeypatch, window,
                          {"acme": _Board(["a", "b", "n"], window=["n"])})
    expected = _list_url("acme") + "&releasedAfter=" + (first - timedelta(days=1)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z")
    assert sent == [_Sent(expected, validated=False)]
    assert (summary.head, summary.complete, summary.new) == (1, 0, 1)
    row = _last_scan(engine, acme)
    assert (row.status, row.released_after, row.board_reported_total, row.board_enumerated) == (
        "head", first - timedelta(days=1), None, None
    )
    assert _misses(engine) == {"a": ("open", 0), "b": ("open", 0), "n": ("open", 0)}
    assert _window_row(engine, acme) == (_list_url("acme"), LISTING_GATE_OFF_KEY, window, first)
    with engine.connect() as conn:
        (coverage,) = load_board_coverage(conn, run_id=summary.run_id)
    assert coverage.board_reported_total is None  # the window's totalFound never reads as stated

    # Its sweep night: in full again, and only this listing counts a miss.
    summary, sent = _scan(engine, settings, monkeypatch, sweep, {"acme": _Board(["a", "n"])})
    assert sent == [_Sent(_list_url("acme"), validated=False)]
    assert summary.complete == 1
    assert _misses(engine) == {"a": ("open", 0), "b": ("open", 1), "n": ("open", 0)}
    assert _window_row(engine, acme) == (_list_url("acme"), LISTING_GATE_OFF_KEY, sweep, sweep)


def test_with_the_flag_off_the_requests_and_rows_are_todays(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = _company(engine, "acme")
    night = _night_on_slot(sweep_slots([(acme, 1)], 7)[acme]) - timedelta(days=2)
    for day in (night, night + timedelta(days=1)):
        summary, sent = _scan(engine, _settings(tmp_path, armed=()), monkeypatch, _at(day),
                              {"acme": _Board(["a", "b"], window=["b"])})
        assert sent == [_Sent(_list_url("acme"), validated=True)]
        assert summary.errors == []
    assert _window_row(engine, acme) is None
    assert _last_scan(engine, acme).released_after is None


def test_a_name_with_no_head_scan_is_reported_and_arms_nothing(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = _company(engine, "acme")
    summary, sent = _scan(engine, _settings(tmp_path, armed=("eightfold",)), monkeypatch,
                          _at(date(2026, 12, 10)), {"acme": _Board(["a"])})
    assert sent == [_Sent(_list_url("acme"), validated=True)]
    assert summary.errors == ["head_scan_providers: 'eightfold' has no head scan; ignored"]
    assert _window_row(engine, acme) is None


def test_a_board_whose_empty_guard_fired_stays_on_full_listings(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T334's drain counts consecutive guarded scans; a window would break the streak unseen. The
    null control is the first test's off night, which lists a window."""
    acme = _company(engine, "acme")
    sweep_night = _night_on_slot(sweep_slots([(acme, 1)], 7)[acme])
    settings = _settings(tmp_path)
    _scan(engine, settings, monkeypatch, _at(sweep_night - timedelta(days=2)),
          {"acme": _Board(["a"])})
    with engine.begin() as conn:
        conn.execute(update(tables.board_scans).values(empty_guarded=True))

    _, sent = _scan(engine, settings, monkeypatch, _at(sweep_night - timedelta(days=1)),
                    {"acme": _Board(["a"], window=[])})
    assert sent == [_Sent(_list_url("acme"), validated=False)]


def _interrupted(engine: Engine, settings: Settings, monkeypatch: pytest.MonkeyPatch,
                 started: datetime, boards: dict[str, _Board]) -> None:
    """A scan killed by Ctrl-C at its second board's apply, as T353's in-process test does."""
    real_apply = coordinator.apply_board
    calls = 0

    def interrupt_second(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(queries, "utcnow", lambda: started)
    monkeypatch.setattr(coordinator, "apply_board", interrupt_second)
    with _host(boards), pytest.raises(KeyboardInterrupt):
        run_scan(engine, settings, finish=False)
    monkeypatch.setattr(coordinator, "apply_board", real_apply)


def test_a_continued_scan_keeps_its_runs_night_across_midnight(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme, beta = _company(engine, "acme"), _company(engine, "beta")
    night = _night_on_slot(sweep_slots([(acme, 1), (beta, 1)], 7)[beta])
    assert (night + timedelta(days=1)).toordinal() % 7 != night.toordinal() % 7
    settings = _settings(tmp_path)
    boards = {"acme": _Board(["a"], window=[]), "beta": _Board(["b"], window=[])}
    _scan(engine, settings, monkeypatch, _at(night - timedelta(days=1)), boards)

    _interrupted(engine, settings, monkeypatch, _at(night, 23), boards)
    assert _last_scan(engine, acme).released_after is not None  # acme settled, on a window
    resumed = _at(night + timedelta(days=1), 1)
    monkeypatch.setattr(queries, "utcnow", lambda: resumed)
    monkeypatch.setattr(coordinator, "utcnow", lambda: resumed)
    with _host(boards) as sent:
        run_scan(engine, settings, finish=False, continue_scan=True)

    # The killed run's night is beta's sweep night; the calendar's (one later) is not.
    assert sent == [_Sent(_list_url("beta"), validated=False)]


def test_a_continued_scan_under_other_head_scan_settings_refuses_by_name(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for slug in ("acme", "beta"):
        _company(engine, slug)
    boards = {"acme": _Board(["a"]), "beta": _Board(["b"])}
    started = _at(date(2026, 12, 10))
    _interrupted(engine, _settings(tmp_path), monkeypatch, started, boards)
    monkeypatch.setattr(coordinator, "utcnow", lambda: started + timedelta(hours=1))
    for changed, name in (
        (_settings(tmp_path, armed=()), "head_scan_providers"),
        (_settings(tmp_path).model_copy(update={"full_sweep_nights": 3}), "full_sweep_nights"),
    ):
        with _host(boards) as sent, pytest.raises(ScanResumeRefusedError) as refusal:
            run_scan(engine, changed, finish=False, continue_scan=True)
        assert refusal.value.field == name
        assert sent == []


def test_a_scan_of_one_board_staggers_it_as_the_nightly_does(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A board's sweep night belongs to the fleet: `scan --company beta` on beta's night sweeps it,
    though beta alone would be staggered onto another night."""
    acme, beta = _company(engine, "acme"), _company(engine, "beta")
    night = _night_on_slot(sweep_slots([(acme, 1), (beta, 1)], 7)[beta])
    assert sweep_slots([(beta, 1)], 7)[beta] != night.toordinal() % 7
    settings = _settings(tmp_path)
    boards = {"acme": _Board(["a"], window=[]), "beta": _Board(["b"], window=[])}
    _scan(engine, settings, monkeypatch, _at(night - timedelta(days=1)), boards)

    monkeypatch.setattr(queries, "utcnow", lambda: _at(night))
    with _host(boards) as sent:
        run_scan(engine, settings, company="beta")
    assert sent == [_Sent(_list_url("beta"), validated=False)]


def _plant(engine: Engine, company: int, status: str, released_after: datetime | None) -> None:
    """A board scan of an earlier run, as the coordinator would have written it."""
    run = queries.insert_run(engine)
    with engine.begin() as conn:
        conn.execute(insert(tables.board_scans).values(
            run_id=run, company_id=company, started_at=_at(date(2026, 12, 1)),
            finished_at=_at(date(2026, 12, 1)), status=status, postings_listed=0,
            pipeline_scan=True, released_after=released_after,
        ))


@pytest.mark.parametrize(("history", "listed_in_full"), [
    # A sweep that ended `partial` deferred rows a window may never reach (their release dates
    # are old), so it is retried in full ...
    (("partial-full", "head-window"), True),
    (("failed-full", "head-window"), True),
    # ... but never the night right after it: that night lists a window, so a board whose sweep
    # keeps failing still finds what is new.
    (("partial-full",), False),
    (("failed-full",), False),
    # The control: a `partial` WINDOW leaves its watermark where it was, and the next window
    # covers what it deferred.
    (("partial-window",), False),
])
def test_a_full_listing_that_did_not_drain_is_retried_every_other_night(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: tuple[str, ...],
    listed_in_full: bool,
) -> None:
    acme = _company(engine, "acme")
    sweep_night = _night_on_slot(sweep_slots([(acme, 1)], 7)[acme])
    settings = _settings(tmp_path)
    _scan(engine, settings, monkeypatch, _at(sweep_night - timedelta(days=3)),
          {"acme": _Board(["a"])})
    for planted in history:
        status, scope = planted.split("-")
        _plant(engine, acme, status, None if scope == "full" else _at(date(2026, 11, 1)))

    _, sent = _scan(engine, settings, monkeypatch, _at(sweep_night - timedelta(days=2)),
                    {"acme": _Board(["a"], window=[])})
    assert ("releasedAfter" not in sent[0].url) is listed_in_full


def test_a_board_unwatched_during_the_scan_lists_in_full_and_the_scan_goes_on(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`companies remove` takes no scan lease: a board selected for the scan can be unwatched
    before its sweep is planned. It then has no slot, and lists in full rather than abort."""
    acme, beta = _company(engine, "acme"), _company(engine, "beta")
    slots = sweep_slots([(acme, 1), (beta, 1)], 7)
    night = date(2026, 12, 10)
    while night.toordinal() % 7 in slots.values():
        night += timedelta(days=1)
    settings = _settings(tmp_path)
    boards = {"acme": _Board(["a"], window=[]), "beta": _Board(["b"], window=[])}
    _scan(engine, settings, monkeypatch, _at(night - timedelta(days=1)), boards)

    real = coordinator._sweep_facts

    def unwatch_beta_first(conn: Any, *args: Any) -> Any:
        with engine.begin() as other:
            other.execute(update(tables.companies).where(tables.companies.c.id == beta)
                          .values(watched=False))
        return real(conn, *args)

    monkeypatch.setattr(coordinator, "_sweep_facts", unwatch_beta_first)
    summary, sent = _scan(engine, settings, monkeypatch, _at(night), boards)
    assert sorted(s.url for s in sent) == sorted([
        _list_url("acme") + "&releasedAfter="
        + (_at(night - timedelta(days=2))).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        _list_url("beta"),
    ])
    assert summary.errors == []


def test_a_gone_detail_in_a_full_listing_still_closes_and_moves_the_watermark(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = _company(engine, "acme")
    sweep_night = _night_on_slot(sweep_slots([(acme, 1)], 7)[acme])
    settings = _settings(tmp_path)
    first = _at(sweep_night - timedelta(days=2))
    _scan(engine, settings, monkeypatch, first, {"acme": _Board(["a", "b"])})

    for misses, night in ((("open", 1), 0), (("closed", 2), 7)):
        started = _at(sweep_night + timedelta(days=night))
        summary, _ = _scan(engine, settings, monkeypatch, started,
                           {"acme": _Board(["a", "g"], gone=["g"])})
        assert (summary.complete, summary.partial, summary.failed) == (1, 0, 0)
        # "b" left the listing; "g" wrote no row, so it has nothing to close
        assert _misses(engine) == {"a": ("open", 0), "b": misses}
        assert _window_row(engine, acme) == (
            _list_url("acme"), LISTING_GATE_OFF_KEY, started, started
        )
        assert "posting g detail: HTTP 404" in _last_scan(engine, acme).error


def test_a_gone_detail_in_a_window_holds_the_watermark(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = _company(engine, "acme")
    sweep_night = _night_on_slot(sweep_slots([(acme, 1)], 7)[acme])
    settings = _settings(tmp_path)
    first = _at(sweep_night - timedelta(days=2))
    _scan(engine, settings, monkeypatch, first, {"acme": _Board(["a"])})

    summary, _ = _scan(engine, settings, monkeypatch, _at(sweep_night - timedelta(days=1)),
                       {"acme": _Board(["a", "g"], window=["g"], gone=["g"])})

    assert (summary.head, summary.partial) == (0, 1)
    assert _window_row(engine, acme) == (_list_url("acme"), LISTING_GATE_OFF_KEY, first, first)
