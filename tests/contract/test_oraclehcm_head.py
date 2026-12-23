"""T340 slice 4: an Oracle HCM head scan reads the newest pages only, by T338's stop rule, unsplit.

`_Board` is the list endpoint serving planted rows newest first in pages of PAGE, `TotalJobsCount`
at offset 0 only and an empty page past the result window (property 6, shrunk to WINDOW rows here
so a fixture stays readable). Each test reads what was actually requested, and the full listing of
the same board is the control: its shadow (`head_pages`) is where a head scan would have stopped,
so a head scan must stop on exactly that page.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from boardwatch.core.clock import utcnow
from boardwatch.core.models import BoardRequest, BoardSnapshot, ListingGate
from boardwatch.core.politeness import Fetcher
from boardwatch.core.settings import Settings
from boardwatch.providers import oraclehcm
from boardwatch.providers.oraclehcm import OracleHCMProvider

pytestmark = pytest.mark.usefixtures("no_real_sleep")

HOST = "acme.fa.us2.oraclecloud.com"
SLUG = f"{HOST}/CX_1"
LIST_PREFIX = f"https://{HOST}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?"
DETAIL_PREFIX = f"https://{HOST}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?"
DETAIL = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "oraclehcm" / "detail_normal.json")
    .read_text()
)
PAGE, WINDOW = 4, 20
TODAY = utcnow().date().isoformat()
OLD = (utcnow().date() - timedelta(days=40)).isoformat()
provider = OracleHCMProvider()


@pytest.fixture(autouse=True)
def _small_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(oraclehcm, "_PAGE_LIMIT", PAGE)
    monkeypatch.setattr(oraclehcm, "_RESULT_WINDOW", WINDOW)
    monkeypatch.setattr(oraclehcm, "_SPLIT_MAX_PAGES", 2 * (WINDOW // PAGE + 1) + 1)


@dataclass
class _Board:
    """Planted pages: each a list of (PostedDate, Title); row n's id is n."""

    pages: list[list[tuple[str, str]]]
    fail_offset: int | None = None
    stated: int | None = None  # the TotalJobsCount at offset 0, when not the rows' own count
    no_total: bool = False  # offset 0 states no TotalJobsCount at all
    repeat_from: int | None = None  # serve page 1 again from this offset on
    reorder: list[int] | None = None  # the rows' order past offset 0 (a tie that moved)
    idless: frozenset[int] = frozenset()  # rows served with `Id: null`
    calls: list[tuple[str | None, int]] = field(default_factory=list)

    def rows(self) -> list[dict[str, Any]]:
        planted = [row for page in self.pages for row in page]
        return [
            {"Id": None if n in self.idless else n, "Title": title,
             "PrimaryLocation": "Austin, TX", "PostedDate": posted}
            for n, (posted, title) in enumerate(planted)
        ]

    @property
    def offsets(self) -> list[int]:
        return [offset for part, offset in self.calls if part is None]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        finder = request.url.params["finder"]
        offset = int(re.search(r"offset=(\d+)", finder).group(1))  # type: ignore[union-attr]
        facet = re.search(r"selectedPostingDatesFacet=(\d+)", finder)
        self.calls.append((facet.group(1) if facet else None, offset))
        if offset == self.fail_offset:
            return httpx.Response(500)
        rows = self.rows()
        if self.reorder is not None and offset > 0:
            rows = [rows[n] for n in self.reorder]
        start = 0 if self.repeat_from is not None and offset >= self.repeat_from else offset
        item: dict[str, Any] = {
            "requisitionList": rows[start : min(start + PAGE, WINDOW)] if start < WINDOW else [],
        }
        if not self.no_total:
            stated = len(rows) if self.stated is None else self.stated
            item["TotalJobsCount"] = stated if offset == 0 else 0
        return httpx.Response(200, json={"items": [item]})


def _page(posted: str, title: str = "Engineer", size: int = PAGE) -> list[tuple[str, str]]:
    return [(posted, title)] * size


def _fetcher(tmp_path: Path) -> Fetcher:
    return Fetcher(Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1))


def _scan(tmp_path: Path, board: _Board, *, head: bool, known: frozenset[str],
          budget: int = 50, gate: ListingGate | None = None) -> BoardSnapshot:
    with respx.mock:
        respx.get(url__startswith=LIST_PREFIX).mock(side_effect=board)
        respx.get(url__startswith=DETAIL_PREFIX).mock(return_value=httpx.Response(200, json=DETAIL))
        return provider.fetch_board(_fetcher(tmp_path), BoardRequest(
            provider="oraclehcm", slug=SLUG, url=provider.board_url(SLUG), known_posting_ids=known,
            detail_budget=budget, listing_gate=gate, head_scan=head,
        ))


def _known(board: _Board, *new: int) -> frozenset[str]:
    return frozenset(str(n) for n in range(len(board.rows())) if n not in new)


def _quiet_after_a_fresh_page() -> _Board:
    """Page 1 fresh, pages 2-3 quiet (the stop), page 4 holds the one new row, page 5 short."""
    return _Board([_page(TODAY), _page(OLD), _page(OLD), _page(OLD), _page(OLD, size=1)])


def test_a_head_scan_stops_where_the_full_listings_shadow_says(tmp_path: Path) -> None:
    full_board, head_board = _quiet_after_a_fresh_page(), _quiet_after_a_fresh_page()
    known = _known(full_board, 13)

    full = _scan(tmp_path, full_board, head=False, known=known)
    head = _scan(tmp_path, head_board, head=True, known=known)

    assert (full.status, full.listing_pages, full.head_pages, full.head_missed) == (
        "complete", 5, 3, 1)
    assert full.board_reported_total == 17 and full.listing_runs == 1
    assert head_board.offsets == [0, 4, 8]
    assert head.listing_pages == full.head_pages
    assert head.listed_ids == frozenset(str(n) for n in range(12))
    assert (head.status, head.head_scan, head.released_after, head.error) == (
        "head", True, None, None)
    assert head.postings == []  # the new row sits past the stop
    # A head is no enumeration of the board: nothing that means the whole board describes it.
    assert (head.board_reported_total, head.board_enumerated) == (None, None)
    assert (head.head_pages, head.head_missed, head.listing_runs) == (None, None, None)


def test_an_unknown_row_the_gate_keeps_keeps_the_head_paging(tmp_path: Path) -> None:
    """Page 2's one unknown row is old: it keeps the head paging when the gate keeps it, and
    counts as quiet when the gate refuses it, as the shadow reads a gated row (T338)."""
    def board() -> _Board:
        return _Board([_page(TODAY), [(OLD, "Nurse")] + _page(OLD, size=PAGE - 1), _page(OLD),
                       _page(OLD), _page(OLD), _page(OLD, size=1)])

    known = _known(board(), PAGE)
    kept, refused = board(), board()
    taken = _scan(tmp_path, kept, head=True, known=known)
    gated = _scan(tmp_path, refused, head=True, known=known,
                  gate=lambda title, *_: "out of field" if title == "Nurse" else None)
    assert kept.offsets == [0, 4, 8, 12]
    assert [p.provider_posting_id for p in taken.postings] == [str(PAGE)]
    assert refused.offsets == [0, 4, 8]
    assert gated.status == "head" and gated.postings == []


@pytest.mark.parametrize(("posted", "offsets"), [
    (OLD, [0, 4, 8]),  # the control: a readable old date is quiet
    ("", [0, 4, 8, 12, 16]),
    ("sometime", [0, 4, 8, 12, 16]),
], ids=["old", "empty", "unreadable"])  # OLD in a name moves at midnight: CI's shards then differ
def test_an_unreadable_date_counts_as_fresh(
    tmp_path: Path, posted: str, offsets: list[int]
) -> None:
    board = _Board([_page(TODAY), _page(posted), _page(posted), _page(OLD), _page(OLD),
                    _page(OLD, size=1)])
    snapshot = _scan(tmp_path, board, head=True, known=_known(board))
    assert board.offsets == offsets
    assert snapshot.status == "head"


def test_a_root_over_the_window_is_read_unsplit(tmp_path: Path) -> None:
    """The control is the same board listed in full, which splits by posting date (T352)."""
    def board() -> _Board:
        return _Board([_page(OLD)] * 6, stated=WINDOW + 4)

    full_board, head_board = board(), board()
    _scan(tmp_path, full_board, head=False, known=_known(full_board))
    head = _scan(tmp_path, head_board, head=True, known=_known(head_board))
    assert {part for part, _ in full_board.calls} == {None, "30", "31"}
    # Every row known and old: pages 1 and 2 are both quiet.
    assert head_board.calls == [(None, 0), (None, 4)]
    assert (head.status, head.head_scan, head.error) == ("head", True, None)


def test_a_head_that_did_not_drain_is_partial_and_still_a_head_scan(tmp_path: Path) -> None:
    over_budget = _quiet_after_a_fresh_page()
    snapshot = _scan(tmp_path, over_budget, head=True, known=_known(over_budget, 1), budget=0)
    assert (snapshot.status, snapshot.head_scan) == ("partial", True)
    assert "detail budget" in (snapshot.error or "")

    failing = _quiet_after_a_fresh_page()
    failing.fail_offset = 4
    snapshot = _scan(tmp_path, failing, head=True, known=_known(failing))
    assert (snapshot.status, snapshot.head_scan) == ("partial", True)
    assert snapshot.listed_ids == frozenset(str(n) for n in range(PAGE))
    assert snapshot.board_reported_total is None


def test_a_failed_head_still_reads_as_a_head_scan(tmp_path: Path) -> None:
    board = _quiet_after_a_fresh_page()
    board.fail_offset = 0
    snapshot = _scan(tmp_path, board, head=True, known=_known(board))
    assert (snapshot.status, snapshot.head_scan) == ("failed", True)


def test_a_head_that_met_the_listings_end_short_of_its_total_did_not_drain(
    tmp_path: Path,
) -> None:
    """The board states 16 and ends after 3 fresh rows, before the stop rule. The control is the
    same listing stating its true 3, which drained."""
    states = {}
    for stated in (16, 3):
        board = _Board([_page(TODAY, size=3)], stated=stated)
        snapshot = _scan(tmp_path, board, head=True, known=_known(board))
        states[stated] = (snapshot.status, "incomplete listing" in (snapshot.error or ""))
    assert states == {16: ("partial", True), 3: ("head", False)}


def test_a_repeated_page_is_the_end_not_a_quiet_page(tmp_path: Path) -> None:
    """Page 1 quiet, then page 1 again. The control is a second quiet page that is a real one,
    which ends the head cleanly on the same request."""
    repeated = _Board([_page(OLD)] * 4, repeat_from=4)
    snapshot = _scan(tmp_path, repeated, head=True, known=_known(repeated))
    assert repeated.offsets == [0, 4]
    assert snapshot.status == "partial" and "added no new postings" in (snapshot.error or "")

    real = _Board([_page(OLD)] * 4)
    assert _scan(tmp_path, real, head=True, known=_known(real)).status == "head"
    assert real.offsets == [0, 4]


@pytest.mark.parametrize("no_total", [False, True])
def test_a_head_that_met_the_result_windows_end_did_not_drain(
    tmp_path: Path, no_total: bool
) -> None:
    """Every row is fresh, so the head never stops, and past the window the list answers empty.
    With a total over the window, and with no total at all, that empty page is the window's end.
    The control is the same fresh listing within the window, read to its true end."""
    states = {}
    for pages in (WINDOW // PAGE + 2, WINDOW // PAGE - 1):
        board = _Board([_page(TODAY)] * pages, no_total=no_total)
        snapshot = _scan(tmp_path, board, head=True, known=_known(board))
        states[pages] = (snapshot.status, "result window's end" in (snapshot.error or ""))
    assert states == {WINDOW // PAGE + 2: ("partial", True), WINDOW // PAGE - 1: ("head", False)}

    # A page that failed is not the window's end: the note names only the end the head met.
    failing = _Board([_page(TODAY)] * (WINDOW // PAGE + 2), no_total=no_total, fail_offset=PAGE)
    snapshot = _scan(tmp_path, failing, head=True, known=_known(failing))
    assert snapshot.status == "partial" and "result window's end" not in (snapshot.error or "")


def test_a_head_whose_listing_moved_while_it_was_read_did_not_drain(tmp_path: Path) -> None:
    """Codex round 1: rows of one date swap between requests, so page 2 serves page 1's row 1
    again and the unknown row 4 moves onto page 1, which was already read: both pages look quiet.
    The control is the same listing that did not move, whose page 2 holds row 4 and keeps paging."""
    def board(moved: bool) -> _Board:
        order = [0, 4, 2, 3, 1, *range(5, 13)] if moved else None
        return _Board([_page(OLD)] * 3 + [_page(OLD, size=1)], reorder=order)

    moved, still = board(True), board(False)
    snapshot = _scan(tmp_path, moved, head=True, known=_known(moved, 4))
    assert moved.offsets == [0, 4]
    assert snapshot.status == "partial" and "served on two pages" in (snapshot.error or "")
    assert _scan(tmp_path, still, head=True, known=_known(still, 4)).status == "head"
    assert still.offsets == [0, 4, 8, 12]


def test_a_head_that_met_a_row_with_no_id_did_not_drain(tmp_path: Path) -> None:
    """Codex round 1: page 1's one fresh row has no Id, so the stop never sees it and pages 1-2
    read quiet before page 3's new row. The control gives that row an Id: it keeps the head
    paging, and the head reads page 3."""
    def board(idless: frozenset[int]) -> _Board:
        return _Board([[(TODAY, "Engineer")] + _page(OLD, size=PAGE - 1), _page(OLD), _page(OLD),
                       _page(OLD), _page(OLD), _page(OLD, size=1)], idless=idless)

    blind, seen = board(frozenset({0})), board(frozenset())
    snapshot = _scan(tmp_path, blind, head=True, known=_known(blind, 8))
    assert snapshot.status == "partial" and "no Id" in (snapshot.error or "")
    control = _scan(tmp_path, seen, head=True, known=_known(seen, 8))
    assert (control.status, seen.offsets) == ("head", [0, 4, 8, 12, 16])
    assert [p.provider_posting_id for p in control.postings] == ["8"]
