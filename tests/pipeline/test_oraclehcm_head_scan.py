"""T340 slice 4 end to end: an armed Oracle HCM board sweeps, then reads its head; a board whose last
full listing was T352's posting-date split keeps listing in full (its run count is NULL, D-723).

Each run's `started_at` is pinned (the clock `insert_run` reads), because the night a run belongs to
is the UTC date of its own start. The host records every list request's offset and facet, so the
tests read what was actually requested. Pages are PAGE rows, so the fixtures stay small.
"""

from __future__ import annotations

import json
import re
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
from boardwatch.providers import base, oraclehcm
from boardwatch.scan.coordinator import run_scan
from boardwatch.scan.sweep import sweep_slots
from boardwatch.store import queries, tables

HOST = "acme.fa.us2.oraclecloud.com"
SLUG = f"{HOST}/CX_1"
LIST_PREFIX = f"https://{HOST}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?"
DETAIL_PREFIX = f"https://{HOST}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?"
DETAIL = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "oraclehcm"
                     / "detail_normal.json").read_text())
PAGE = 4
FULL = [(None, offset) for offset in (0, 4, 8, 12, 16)]
HEAD = [(None, offset) for offset in (0, 4, 8)]
pytestmark = pytest.mark.usefixtures("no_real_sleep")


@pytest.fixture(autouse=True)
def _small_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oraclehcm, "_PAGE_LIMIT", PAGE)


def _posted(day: date, recent: int, older: int) -> list[tuple[str, str]]:
    """`recent` rows posted that day, then `older` rows 40 days before: (PostedDate, facet)."""
    return ([(day.isoformat(), "30")] * recent
            + [((day - timedelta(days=40)).isoformat(), "31")] * older)


@contextmanager
def _host(posted: list[tuple[str, str]]) -> Iterator[list[tuple[str | None, int]]]:
    calls: list[tuple[str | None, int]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        finder = request.url.params["finder"]
        offset = int(re.search(r"offset=(\d+)", finder).group(1))  # type: ignore[union-attr]
        facet = re.search(r"selectedPostingDatesFacet=(\d+)", finder)
        part = facet.group(1) if facet else None
        calls.append((part, offset))
        rows = [{"Id": n, "Title": f"Engineer {n}", "PrimaryLocation": "Austin, TX",
                 "PostedDate": day} for n, (day, kind) in enumerate(posted)
                if part in (None, kind)]
        window = oraclehcm._RESULT_WINDOW
        served = rows[offset : min(offset + PAGE, window)] if offset < window else []
        item = {"TotalJobsCount": len(rows) if offset == 0 else 0, "requisitionList": served}
        return httpx.Response(200, json={"items": [item]})

    with respx.mock(assert_all_called=False) as mock:
        mock.get(url__startswith=LIST_PREFIX).mock(side_effect=respond)
        mock.get(url__startswith=DETAIL_PREFIX).mock(return_value=httpx.Response(200, json=DETAIL))
        yield calls


def _settings(tmp_path: Path, armed: tuple[str, ...] = ("oraclehcm",)) -> Settings:
    return Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1, scan_workers=1,
                    detail_fetch_budget=500, head_scan_providers=armed)


def _company(engine: Engine) -> int:
    with engine.begin() as conn:
        return int(conn.execute(insert(tables.companies).values(
            name="Acme", provider="oraclehcm", slug=SLUG, source="user", watched=True,
        )).inserted_primary_key[0])


def _off_night(company: int) -> date:
    """The first date from 2026-12-10 whose next night is not the board's sweep slot of 7."""
    slot = sweep_slots([(company, 5)], 7)[company]
    day = date(2026, 12, 10)
    while (day.toordinal() + 1) % 7 == slot:
        day += timedelta(days=1)
    return day


def _scan(engine: Engine, settings: Settings, monkeypatch: pytest.MonkeyPatch, day: date,
          posted: list[tuple[str, str]]) -> list[tuple[str | None, int]]:
    # The run's start and the provider's "today" (the stop and the shadow read it): the rows are
    # dated from `day`, so on the wall clock they would go stale a day after it.
    for module in (queries, oraclehcm, base):
        monkeypatch.setattr(module, "utcnow", lambda: datetime.combine(day, time(10)))
    with _host(posted) as calls:
        run_scan(engine, settings, finish=False)
    return calls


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


@pytest.mark.parametrize(("armed", "second"), [(("oraclehcm",), HEAD), ((), FULL)])
def test_an_armed_board_sweeps_then_reads_its_head(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    armed: tuple[str, ...], second: list[tuple[str | None, int]],
) -> None:
    """Page 1 fresh, then old pages: a head stops after page 3. The control is the flag off."""
    acme = _company(engine)
    first = _off_night(acme)
    settings = _settings(tmp_path, armed)
    assert _scan(engine, settings, monkeypatch, first, _posted(first, 4, 13)) == FULL
    row = _last_scan(engine, acme)
    assert (row.status, row.head_scan, row.listing_runs) == ("complete", False, 1)

    nxt = first + timedelta(days=1)
    assert _scan(engine, settings, monkeypatch, nxt, _posted(nxt, 4, 13)) == second
    row = _last_scan(engine, acme)
    assert (row.status, row.head_scan) == (("head", True) if armed else ("complete", False))
    # A drained head moves only `released_through` (D-723); with the flag off there is no row.
    at = datetime.combine(first, time(10))
    assert _window(engine, acme) == ((at + timedelta(days=1), at) if armed else None)


def test_a_board_whose_last_full_listing_was_split_lists_in_full(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over a window of 8 the full listing splits by posting date and records no run count, so the
    next night lists in full again (and splits). The control is the first test's second night."""
    monkeypatch.setattr(oraclehcm, "_RESULT_WINDOW", 8)
    acme = _company(engine)
    first = _off_night(acme)
    settings = _settings(tmp_path)
    for day in (first, first + timedelta(days=1)):
        calls = _scan(engine, settings, monkeypatch, day, _posted(day, 4, 8))
        assert {part for part, _ in calls} == {None, "30", "31"}
        row = _last_scan(engine, acme)
        assert (row.status, row.head_scan, row.listing_runs) == ("complete", False, None)
