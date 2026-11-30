"""T348: a SmartRecruiters window lists only what was released after `request.released_after`.

Every listing page carries `releasedAfter` (an offset must count inside the window's own
`totalFound`), a drained window is `head`, and no snapshot of a window states the board's totals:
its `totalFound` and ids are the slice's. A failed or partial window still says it was a window.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from boardwatch.core.models import BoardRequest
from boardwatch.core.politeness import Fetcher
from boardwatch.core.settings import Settings
from boardwatch.providers.smartrecruiters import SmartRecruitersProvider

BASE = "https://api.smartrecruiters.com/v1/companies/acme/postings"
LIST_URL = f"{BASE}?limit=100&offset=0"
WINDOW = datetime(2026, 11, 30, 10, 0, 5)
STAMP = "2026-11-30T10:00:05.000Z"  # the form T348 verified the filter with
DETAIL = (Path(__file__).resolve().parents[1] / "fixtures" / "smartrecruiters"
          / "detail_normal.json").read_text()

provider = SmartRecruitersProvider()
pytestmark = pytest.mark.usefixtures("no_real_sleep")


def _page_url(offset: int, window: bool = True) -> str:
    return f"{BASE}?limit=100&offset={offset}" + (f"&releasedAfter={STAMP}" if window else "")


def _entry(pid: str) -> dict[str, Any]:
    return {"id": pid, "name": f"Job {pid}", "company": {"identifier": "acme"},
            "location": {"city": "Austin", "country": "us", "remote": False, "hybrid": False}}


def _page(ids: list[str], total: int) -> dict[str, Any]:
    return {"offset": 0, "limit": 100, "totalFound": total, "content": [_entry(i) for i in ids]}


def _details(ids: list[str], status: int = 200) -> None:
    for pid in set(ids):
        respx.get(f"{BASE}/{pid}").mock(return_value=httpx.Response(status, text=DETAIL))


def _fetch(tmp_path: Path, window: datetime | None = WINDOW) -> Any:
    fetcher = Fetcher(Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1,
                               per_host_delay_seconds=0.25))
    request = BoardRequest(provider="smartrecruiters", slug="acme", url=LIST_URL,
                           detail_budget=500, released_after=window)
    return provider.fetch_board(fetcher, request)


def _listing_calls() -> list[str]:
    return [str(c.request.url) for c in respx.calls if "?" in str(c.request.url)]


def _detail_calls() -> list[str]:
    return [str(c.request.url) for c in respx.calls if "?" not in str(c.request.url)]


@respx.mock
def test_a_window_filters_every_page_and_reads_as_a_head_with_no_board_totals(
    tmp_path: Path,
) -> None:
    first = [str(100000 + i) for i in range(100)]
    respx.get(_page_url(0)).mock(return_value=httpx.Response(200, json=_page(first, 102)))
    respx.get(_page_url(100)).mock(
        return_value=httpx.Response(200, json=_page(["200000", "200001"], 102))
    )
    _details([*first, "200000", "200001"])

    snap = _fetch(tmp_path)

    assert _listing_calls() == [_page_url(0), _page_url(100)]
    assert (snap.status, snap.error, snap.url, snap.released_after) == ("head", None, LIST_URL,
                                                                        WINDOW)
    assert len(snap.postings) == 102 and len(snap.listed_ids) == 102
    assert (snap.board_reported_total, snap.board_enumerated) == (None, None)
    assert (snap.listing_pages, snap.head_pages, snap.head_missed, snap.listing_runs) == (
        2, None, None, None
    )


@respx.mock
def test_a_window_fetches_one_detail_per_id_and_a_full_listing_is_unchanged(
    tmp_path: Path,
) -> None:
    """A posting released while the window pages shifts its offsets, so a row repeats. The full
    listing is the null control: with the flag off its requests must not change, repeat included."""
    repeated = [str(100000 + i) for i in range(100)]
    for window in (True, False):
        respx.get(_page_url(0, window)).mock(
            return_value=httpx.Response(200, json=_page(repeated, 101))
        )
        respx.get(_page_url(100, window)).mock(
            return_value=httpx.Response(200, json=_page(["100099"], 101))  # page 1's last row
        )
    _details(repeated)

    windowed = _fetch(tmp_path)
    assert sorted(_detail_calls()) == sorted(f"{BASE}/{pid}" for pid in repeated)
    before = len(_detail_calls())
    full = _fetch(tmp_path, window=None)
    assert len(_detail_calls()) - before == 101  # the repeat is fetched twice, as before T348

    # Both lists are short of their 101 distinct ids, so both are partial: nothing closes on them.
    assert (windowed.status, full.status) == ("partial", "partial")


@respx.mock
def test_a_window_that_fails_part_way_is_partial_and_still_a_window(tmp_path: Path) -> None:
    first = [str(100000 + i) for i in range(100)]
    respx.get(_page_url(0)).mock(return_value=httpx.Response(200, json=_page(first, 150)))
    respx.get(_page_url(100)).mock(return_value=httpx.Response(503))
    _details(first)

    snap = _fetch(tmp_path)

    assert (snap.status, snap.released_after) == ("partial", WINDOW)
    assert (snap.board_reported_total, snap.board_enumerated) == (None, None)


@respx.mock
@pytest.mark.parametrize("case", ["listing", "details"])
def test_a_failed_window_is_still_a_window(tmp_path: Path, case: str) -> None:
    if case == "listing":
        respx.get(_page_url(0)).mock(return_value=httpx.Response(503))
    else:
        respx.get(_page_url(0)).mock(return_value=httpx.Response(200, json=_page(["1", "2"], 2)))
        _details(["1", "2"], status=503)

    snap = _fetch(tmp_path)

    assert (snap.status, snap.released_after) == ("failed", WINDOW)
    assert (snap.board_reported_total, snap.board_enumerated) == (None, None)


@respx.mock
def test_an_empty_window_drains(tmp_path: Path) -> None:
    respx.get(_page_url(0)).mock(return_value=httpx.Response(200, json=_page([], 0)))
    snap = _fetch(tmp_path)
    assert (snap.status, snap.postings, snap.listed_ids) == ("head", [], frozenset())


@respx.mock
def test_a_repeat_never_spends_the_detail_budget_of_a_new_id(tmp_path: Path) -> None:
    """101 distinct ids, one listed twice, and a budget of exactly 101: deduped before the budget,
    every id is fetched and the window drains; deduped after it, the last id would be deferred."""
    first = [str(100000 + i) for i in range(100)]
    respx.get(_page_url(0)).mock(return_value=httpx.Response(200, json=_page(first, 101)))
    respx.get(_page_url(100)).mock(
        return_value=httpx.Response(200, json=_page(["100099", "200000"], 101))
    )
    _details([*first, "200000"])
    fetcher = Fetcher(Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1,
                               per_host_delay_seconds=0.25))
    request = BoardRequest(provider="smartrecruiters", slug="acme", url=LIST_URL,
                           detail_budget=101, released_after=WINDOW)

    snap = provider.fetch_board(fetcher, request)

    assert (snap.status, snap.detail_deferred, len(snap.postings)) == ("head", 0, 101)
