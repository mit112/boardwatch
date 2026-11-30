"""T340/T348: the window watermark moves only on a DRAINED listing, in the apply's transaction.

Drained: a window read to its end with every detail fetched (`head` with `released_after`), or a
full listing that was `complete` and not refused by the empty guard. Everything else leaves the
row as it was, so what it deferred or missed is asked for again from the old watermark.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, insert, select

from boardwatch.core.models import BoardRequest, BoardSnapshot, RawPosting
from boardwatch.core.politeness import Fetcher, FetchFailure, HostPacing
from boardwatch.core.settings import Settings
from boardwatch.scan.apply import apply_board
from boardwatch.scan.workers import board_deadline_snapshot, fetch_board_job
from boardwatch.store import tables
from boardwatch.store.coverage_queries import load_board_coverage
from boardwatch.store.queries import insert_run

URL = "https://api.smartrecruiters.com/v1/companies/acme/postings?limit=100&offset=0"
GATE = "gate-a"
NIGHT1 = datetime(2026, 12, 1, 10, 0)
NIGHT2 = NIGHT1 + timedelta(days=1)
WINDOW = NIGHT1 - timedelta(days=1)


def _company(engine: Engine) -> int:
    with engine.begin() as conn:
        return int(conn.execute(insert(tables.companies).values(
            name="Acme", provider="smartrecruiters", slug="acme", source="user", watched=True,
        )).inserted_primary_key[0])


def _posting(pid: str) -> RawPosting:
    return RawPosting(provider_posting_id=pid, title=f"Job {pid}", url=f"https://x/{pid}",
                      locations=[], body_text="b", raw_json={"id": pid})


def _snapshot(status: str, *, window: datetime | None = None, ids: tuple[str, ...] = ("a",)
              ) -> BoardSnapshot:
    rows = [] if status == "failed" else [_posting(i) for i in ids]
    return BoardSnapshot(status=status, postings=rows, url=URL, listed_ids=frozenset(ids),
                         released_after=window, error="x" if status in ("partial", "failed") else None)


def _apply(engine: Engine, company: int, snapshot: BoardSnapshot, at: datetime | None,
           gate: str = GATE) -> None:
    apply_board(engine, snapshot, company, insert_run(engine), gate_key=gate, watermark_at=at)


def _window_row(engine: Engine, company: int) -> tuple[Any, ...] | None:
    with engine.connect() as conn:
        row = conn.execute(
            select(tables.board_windows.c.board_url, tables.board_windows.c.gate_key,
                   tables.board_windows.c.released_through, tables.board_windows.c.swept_through)
            .where(tables.board_windows.c.company_id == company)
        ).first()
    return None if row is None else tuple(row)


def test_a_drained_full_listing_writes_both_instants_under_its_binding(engine: Engine) -> None:
    company = _company(engine)
    _apply(engine, company, _snapshot("complete"), NIGHT1)
    assert _window_row(engine, company) == (URL, GATE, NIGHT1, NIGHT1)


def test_a_drained_window_moves_only_the_release_watermark(engine: Engine) -> None:
    company = _company(engine)
    _apply(engine, company, _snapshot("complete"), NIGHT1)
    _apply(engine, company, _snapshot("head", window=WINDOW), NIGHT2)
    assert _window_row(engine, company) == (URL, GATE, NIGHT2, NIGHT1)


@pytest.mark.parametrize(("status", "window"), [
    ("partial", None), ("failed", None), ("partial", WINDOW), ("failed", WINDOW),
    # A `head` with no window is a head scan of another provider (slices 3-4): not a drained window.
    ("head", None),
])
def test_a_listing_that_did_not_drain_moves_nothing(
    engine: Engine, status: str, window: datetime | None
) -> None:
    company = _company(engine)
    _apply(engine, company, _snapshot("complete"), NIGHT1)
    _apply(engine, company, _snapshot(status, window=window), NIGHT2)
    assert _window_row(engine, company) == (URL, GATE, NIGHT1, NIGHT1)


def test_a_guarded_empty_listing_moves_nothing(engine: Engine) -> None:
    company = _company(engine)
    _apply(engine, company, _snapshot("complete"), NIGHT1)
    _apply(engine, company, _snapshot("complete", ids=()), NIGHT2)  # the board still holds `a`
    assert _window_row(engine, company) == (URL, GATE, NIGHT1, NIGHT1)


def test_no_instant_moves_backward(engine: Engine) -> None:
    company = _company(engine)
    _apply(engine, company, _snapshot("complete"), NIGHT2)
    _apply(engine, company, _snapshot("complete"), NIGHT1)
    _apply(engine, company, _snapshot("head", window=WINDOW), NIGHT1)
    assert _window_row(engine, company) == (URL, GATE, NIGHT2, NIGHT2)


def test_a_window_under_another_gate_moves_nothing_and_a_full_listing_rebinds(
    engine: Engine,
) -> None:
    company = _company(engine)
    _apply(engine, company, _snapshot("complete"), NIGHT1)
    _apply(engine, company, _snapshot("head", window=WINDOW), NIGHT2, gate="gate-b")
    assert _window_row(engine, company) == (URL, GATE, NIGHT1, NIGHT1)
    # A full listing under the new gate rebinds even to an EARLIER instant: the old row's instants
    # were read under the other gate and say nothing about this one.
    _apply(engine, company, _snapshot("complete"), NIGHT1 - timedelta(hours=1), gate="gate-b")
    assert _window_row(engine, company) == (URL, "gate-b", NIGHT1 - timedelta(hours=1),
                                            NIGHT1 - timedelta(hours=1))


def test_a_window_on_a_board_with_no_row_writes_none(engine: Engine) -> None:
    company = _company(engine)
    _apply(engine, company, _snapshot("head", window=WINDOW), NIGHT2)
    assert _window_row(engine, company) is None


def test_an_unarmed_board_writes_no_row(engine: Engine) -> None:
    company = _company(engine)
    _apply(engine, company, _snapshot("complete"), None)
    assert _window_row(engine, company) is None


@pytest.mark.parametrize("status", ["head", "partial", "failed"])
def test_every_scan_row_of_a_window_records_its_bound(engine: Engine, status: str) -> None:
    company = _company(engine)
    _apply(engine, company, _snapshot(status, window=WINDOW), NIGHT2)
    _apply(engine, company, _snapshot("complete"), NIGHT2)
    with engine.connect() as conn:
        bounds = conn.execute(
            select(tables.board_scans.c.released_after).order_by(tables.board_scans.c.id)
        ).scalars().all()
    assert bounds == [WINDOW, None]


class _Overruns:
    """Makes one request, then overruns its board's clock, so the next one is refused unsent."""

    name = "smartrecruiters"

    def fetch_board(self, fetcher: Fetcher, request: BoardRequest) -> BoardSnapshot:
        fetcher.get(request.url)
        time.sleep(0.15)
        try:
            fetcher.get(request.url)
        except FetchFailure as exc:
            return BoardSnapshot(status="failed", postings=[], url=request.url, error=str(exc))
        raise AssertionError("the board's clock did not refuse the second request")


def test_the_cap_verdict_on_a_window_still_reads_as_a_window(tmp_path: Path) -> None:
    """Both halves of the cap (`scan/workers.py`): the thread's own clock, and the coordinator's
    verdict on a board whose thread it gave up on."""
    fetcher = Fetcher(
        Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1),
        client=httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))),
        pacing=HostPacing(),
    )
    request = BoardRequest(provider="smartrecruiters", slug="acme", url=URL, released_after=WINDOW)
    cut = fetch_board_job(_Overruns(), fetcher, request, time.monotonic() + 0.1, 0.1)
    assert cut.status == "failed" and "board deadline" in (cut.error or "")
    assert cut.released_after == WINDOW
    verdict = board_deadline_snapshot(URL, 0.1, 0.2, released_after=request.released_after)
    assert verdict.released_after == WINDOW


def test_coverage_reads_a_scoped_scan_as_stale_and_an_unscoped_one_as_measured(
    engine: Engine,
) -> None:
    """A window states no total and is `stale`, whatever its status but `failed`; the same
    `partial` over the whole board, stating its total, is the control that stays `measured`."""
    company = _company(engine)
    buckets = {}
    for window, total in ((WINDOW, None), (None, 4)):
        run = insert_run(engine)
        snapshot = _snapshot("partial", window=window).model_copy(
            update={"board_reported_total": total})
        apply_board(engine, snapshot, company, run, gate_key=GATE, watermark_at=NIGHT2)
        with engine.connect() as conn:
            (coverage,) = load_board_coverage(conn, run_id=run)
        buckets[window] = (coverage.bucket, coverage.board_reported_total)
    assert buckets == {WINDOW: ("stale", None), None: ("measured", 4)}


def _head(status: str) -> BoardSnapshot:
    """A head scan (T340 slice 3): no bound, flagged by `head_scan` alone."""
    return _snapshot(status).model_copy(update={"head_scan": True})


def test_a_drained_head_scan_moves_only_the_release_watermark(engine: Engine) -> None:
    """The control is `("head", None)` above: the same status unflagged moves nothing."""
    company = _company(engine)
    _apply(engine, company, _snapshot("complete"), NIGHT1)
    _apply(engine, company, _head("head"), NIGHT2)
    assert _window_row(engine, company) == (URL, GATE, NIGHT2, NIGHT1)


@pytest.mark.parametrize("status", ["partial", "failed"])
def test_a_head_scan_that_did_not_drain_moves_nothing(engine: Engine, status: str) -> None:
    company = _company(engine)
    _apply(engine, company, _snapshot("complete"), NIGHT1)
    _apply(engine, company, _head(status), NIGHT2)
    assert _window_row(engine, company) == (URL, GATE, NIGHT1, NIGHT1)


def test_a_head_scan_on_a_board_with_no_row_writes_none(engine: Engine) -> None:
    company = _company(engine)
    _apply(engine, company, _head("head"), NIGHT2)
    assert _window_row(engine, company) is None


@pytest.mark.parametrize("status", ["head", "partial", "failed"])
def test_every_scan_row_of_a_head_scan_says_so_and_records_no_bound(
    engine: Engine, status: str
) -> None:
    company = _company(engine)
    _apply(engine, company, _head(status), NIGHT2)
    _apply(engine, company, _snapshot("complete"), NIGHT2)
    with engine.connect() as conn:
        rows = conn.execute(
            select(tables.board_scans.c.head_scan, tables.board_scans.c.released_after)
            .order_by(tables.board_scans.c.id)
        ).all()
    assert [tuple(r) for r in rows] == [(True, None), (False, None)]


def test_the_cap_verdict_on_a_head_scan_still_reads_as_a_head_scan(tmp_path: Path) -> None:
    fetcher = Fetcher(
        Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1),
        client=httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))),
        pacing=HostPacing(),
    )
    request = BoardRequest(provider="workday", slug="acme", url=URL, head_scan=True)
    cut = fetch_board_job(_Overruns(), fetcher, request, time.monotonic() + 0.1, 0.1)
    assert cut.status == "failed" and "board deadline" in (cut.error or "")
    assert (cut.head_scan, cut.released_after) == (True, None)
    verdict = board_deadline_snapshot(URL, 0.1, 0.2, head_scan=request.head_scan)
    assert verdict.head_scan


def test_coverage_reads_a_head_scan_that_did_not_drain_as_stale(engine: Engine) -> None:
    """A `partial` head states no total; unflagged, the same row is the control that would read as
    `enumerated_only`, a claim about the whole board."""
    company = _company(engine)
    buckets = {}
    for flagged in (True, False):
        run = insert_run(engine)
        snapshot = _snapshot("partial").model_copy(update={"head_scan": flagged})
        apply_board(engine, snapshot, company, run, gate_key=GATE, watermark_at=NIGHT2)
        with engine.connect() as conn:
            (coverage,) = load_board_coverage(conn, run_id=run)
        buckets[flagged] = coverage.bucket
    assert buckets == {True: "stale", False: "enumerated_only"}
