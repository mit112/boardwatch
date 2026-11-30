"""T340 slice 3 end to end: an armed Workday board sweeps, then reads its head, then sweeps.

Each run's `started_at` is pinned (the clock `insert_run` reads), because the night a run belongs to
is the UTC date of its own start. The host records every listing POST's offset, so the tests read
what was actually requested: a head stops after two quiet pages, a full listing reads to the end.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import Engine, insert, select

from boardwatch.core.settings import Settings
from boardwatch.scan.coordinator import run_scan
from boardwatch.scan.sweep import sweep_slots
from boardwatch.store import queries, tables

HOST = "acme.wd5.myworkdayjobs.com"
SLUG = f"{HOST}/acme/AcmeCareers"
DETAIL = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "workday"
                     / "detail_normal.json").read_text())
TODAY, OLD = "Posted Today", "Posted 30+ Days Ago"
#: Page 1 fresh, then old pages: a head stops after page 3. 85 rows, five pages.
ONE_RUN = [TODAY] * 20 + [OLD] * 65
#: Two date runs (D-715): fresh rows restart on page 4, past the head's stop.
TWO_RUNS = [TODAY] * 20 + [OLD] * 40 + [TODAY] * 20 + [OLD] * 5
pytestmark = pytest.mark.usefixtures("no_real_sleep")


@contextmanager
def _host(posted: list[str]) -> Iterator[list[int]]:
    offsets: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=DETAIL)
        offset = json.loads(request.content)["offset"]
        offsets.append(offset)
        rows = [{"title": f"Engineer {n}", "externalPath": f"/job/Austin/Role_JR{n}",
                 "locationsText": "Austin, TX", "postedOn": text}
                for n, text in enumerate(posted)][offset: offset + 20]
        return httpx.Response(200, json={"jobPostings": rows, "facets": [],
                                         "total": len(posted) if offset == 0 else 0})

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host=HOST).mock(side_effect=respond)
        yield offsets


def _settings(tmp_path: Path, armed: tuple[str, ...] = ("workday",)) -> Settings:
    return Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1, scan_workers=1,
                    detail_fetch_budget=500, head_scan_providers=armed)


def _company(engine: Engine) -> int:
    with engine.begin() as conn:
        return int(conn.execute(insert(tables.companies).values(
            name="Acme", provider="workday", slug=SLUG, source="user", watched=True,
        )).inserted_primary_key[0])


def _sweep_night(company: int) -> date:
    """The first date from 2026-12-10 whose night is the board's sweep slot of 7."""
    slot = sweep_slots([(company, 5)], 7)[company]
    day = date(2026, 12, 10)
    while day.toordinal() % 7 != slot:
        day += timedelta(days=1)
    return day


def _scan(engine: Engine, settings: Settings, monkeypatch: pytest.MonkeyPatch, day: date,
          posted: list[str]) -> list[int]:
    monkeypatch.setattr(queries, "utcnow", lambda: datetime.combine(day, time(10)))
    with _host(posted) as offsets:
        run_scan(engine, settings, finish=False)
    return offsets


def _last_scan(engine: Engine, company: int) -> Any:
    with engine.connect() as conn:
        return conn.execute(select(tables.board_scans).where(
            tables.board_scans.c.company_id == company
        ).order_by(tables.board_scans.c.id.desc())).first()


def _window(engine: Engine, company: int) -> tuple[Any, ...] | None:
    with engine.connect() as conn:
        row = conn.execute(select(
            tables.board_windows.c.released_through, tables.board_windows.c.swept_through,
        ).where(tables.board_windows.c.company_id == company)).first()
    return None if row is None else tuple(row)


FULL = [0, 20, 40, 60, 80]
HEAD = [0, 20, 40]


def test_an_armed_board_sweeps_reads_its_head_then_sweeps_on_its_night(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = _company(engine)
    sweep = _sweep_night(acme)
    first = sweep - timedelta(days=6)
    settings = _settings(tmp_path)

    assert _scan(engine, settings, monkeypatch, first, ONE_RUN) == FULL  # no row yet
    row = _last_scan(engine, acme)
    assert (row.status, row.head_scan, row.listing_runs) == ("complete", False, 1)

    assert _scan(engine, settings, monkeypatch, first + timedelta(days=1), ONE_RUN) == HEAD
    row = _last_scan(engine, acme)
    assert (row.status, row.head_scan, row.released_after, row.board_reported_total) == (
        "head", True, None, None)
    at = datetime.combine(first, time(10))
    assert _window(engine, acme) == (at + timedelta(days=1), at)
    with engine.connect() as conn:  # a head closes nothing and counts no miss
        assert set(conn.execute(select(tables.postings.c.status,
                                       tables.postings.c.consecutive_missing)).all()) == {("open", 0)}

    # The head row's NULL run count never stands in for the full listing's (D-715).
    assert _scan(engine, settings, monkeypatch, first + timedelta(days=2), ONE_RUN) == HEAD
    assert _scan(engine, settings, monkeypatch, sweep, ONE_RUN) == FULL


def test_with_the_flag_off_every_night_lists_in_full(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = _company(engine)
    first = _sweep_night(acme) - timedelta(days=6)
    settings = _settings(tmp_path, armed=())
    for night in range(2):
        assert _scan(engine, settings, monkeypatch, first + timedelta(days=night), ONE_RUN) == FULL
    assert _last_scan(engine, acme).head_scan is False
    assert _window(engine, acme) is None


def test_the_first_scan_after_a_missed_night_lists_in_full(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control is the first test's second night, one night on, which reads the head."""
    acme = _company(engine)
    first = _sweep_night(acme) - timedelta(days=6)
    settings = _settings(tmp_path)
    _scan(engine, settings, monkeypatch, first, ONE_RUN)
    assert _scan(engine, settings, monkeypatch, first + timedelta(days=2), ONE_RUN) == FULL
    assert _scan(engine, settings, monkeypatch, first + timedelta(days=3), ONE_RUN) == HEAD


def test_a_board_whose_last_full_listing_had_two_date_runs_lists_in_full(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acme = _company(engine)
    first = _sweep_night(acme) - timedelta(days=6)
    settings = _settings(tmp_path)
    _scan(engine, settings, monkeypatch, first, TWO_RUNS)
    assert _last_scan(engine, acme).listing_runs == 2
    assert _scan(engine, settings, monkeypatch, first + timedelta(days=1), TWO_RUNS) == FULL


def test_a_board_holding_no_open_postings_lists_in_full(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty board drains (the guard fires only on a board that holds open postings), so its
    row exists; it still lists in full, as the scan row says (one page either way)."""
    acme = _company(engine)
    first = _sweep_night(acme) - timedelta(days=6)
    settings = _settings(tmp_path)
    _scan(engine, settings, monkeypatch, first, [])
    assert _window(engine, acme) is not None
    _scan(engine, settings, monkeypatch, first + timedelta(days=1), [])
    assert (_last_scan(engine, acme).status, _last_scan(engine, acme).head_scan) == (
        "complete", False)
