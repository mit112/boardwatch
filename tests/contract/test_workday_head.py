"""T340 slice 3: a Workday head scan reads the newest pages only, by T338's stop rule, unsplit.

`_Board` is a CXS search endpoint serving planted pages of 20 in order, with `total` stated at
offset 0. Each test reads what was actually requested (the POSTs and their offsets), and the full
listing of the same board is the control: its shadow (`head_pages`) is where a head scan would have
stopped, so a head scan must stop on exactly that page.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from boardwatch.core.models import BoardRequest, BoardSnapshot, ListingGate
from boardwatch.core.politeness import Fetcher
from boardwatch.core.settings import Settings
from boardwatch.providers.workday import WorkdayProvider
from tests.contract.test_workday_split import _planted, _Tenant

pytestmark = pytest.mark.usefixtures("no_real_sleep")

HOST = "acme.wd5.myworkdayjobs.com"
SLUG = f"{HOST}/acme/AcmeCareers"
LIST_URL = f"https://{HOST}/wday/cxs/acme/AcmeCareers/jobs"
DETAIL = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "workday" / "detail_normal.json").read_text()
)
TODAY, OLD = "Posted Today", "Posted 30+ Days Ago"


@dataclass
class _Board:
    """Planted pages: each a list of (postedOn, title); row n's id is JR{n}."""

    pages: list[list[tuple[str, str]]]
    fail_offset: int | None = None
    stated: int | None = None  # the `total` at offset 0, when not the rows' own count
    repeat_from: int | None = None  # serve page 1 again from this offset on (the wrap)
    offsets: list[int] = field(default_factory=list)

    def rows(self) -> list[dict[str, Any]]:
        out, n = [], 0
        for page in self.pages:
            for posted, title in page:
                out.append({"title": title, "externalPath": f"/job/Austin/Role_JR{n}",
                            "locationsText": "Austin, TX", "postedOn": posted})
                n += 1
        return out

    def __call__(self, request: httpx.Request) -> httpx.Response:
        offset = json.loads(request.content)["offset"]
        self.offsets.append(offset)
        if offset == self.fail_offset:
            return httpx.Response(500)
        rows = self.rows()
        start = 0 if self.repeat_from is not None and offset >= self.repeat_from else offset
        payload: dict[str, Any] = {"jobPostings": rows[start: start + 20], "total": 0,
                                   "facets": []}
        if offset == 0:
            payload["total"] = len(rows) if self.stated is None else self.stated
        return httpx.Response(200, json=payload)


def _page(posted: str, title: str = "Engineer", size: int = 20) -> list[tuple[str, str]]:
    return [(posted, title)] * size


def _fetcher(tmp_path: Path) -> Fetcher:
    return Fetcher(Settings(data_dir=tmp_path, config_dir=tmp_path, retry_attempts=1))


def _scan(tmp_path: Path, board: _Board | _Tenant, *, head: bool, known: frozenset[str],
          budget: int = 50, gate: ListingGate | None = None) -> BoardSnapshot:
    with respx.mock:
        respx.post(LIST_URL).mock(side_effect=board)
        respx.get(url__regex=rf"https://{HOST}/wday/cxs/acme/AcmeCareers/job/.*").mock(
            return_value=httpx.Response(200, json=DETAIL)
        )
        return WorkdayProvider().fetch_board(_fetcher(tmp_path), BoardRequest(
            provider="workday", slug=SLUG, url=LIST_URL, known_posting_ids=known,
            detail_budget=budget, listing_gate=gate, head_scan=head,
        ))


def _known(board: _Board, *new: int) -> frozenset[str]:
    return frozenset(f"JR{n}" for n in range(len(board.rows())) if n not in new)


def _quiet_after_a_fresh_page() -> _Board:
    """Page 1 fresh, pages 2-3 quiet (the stop), page 4 holds the one new row, page 5 short."""
    return _Board([_page(TODAY), _page(OLD), _page(OLD), _page(OLD), _page(OLD, size=5)])


def test_a_head_scan_stops_where_the_full_listings_shadow_says(tmp_path: Path) -> None:
    full_board, head_board = _quiet_after_a_fresh_page(), _quiet_after_a_fresh_page()
    known = _known(full_board, 65)

    full = _scan(tmp_path, full_board, head=False, known=known)
    head = _scan(tmp_path, head_board, head=True, known=known)

    assert (full.status, full.listing_pages, full.head_pages, full.head_missed) == (
        "complete", 5, 3, 1)
    assert head_board.offsets == [0, 20, 40]
    assert head.listing_pages == full.head_pages
    assert head.listed_ids == frozenset(f"JR{n}" for n in range(60))
    assert (head.status, head.head_scan, head.released_after) == ("head", True, None)
    assert head.postings == []  # the new row sits past the stop
    # A head is no enumeration of the board: nothing that means the whole board describes it.
    assert (head.board_reported_total, head.board_enumerated, head.board_total_censored) == (
        None, None, None)
    assert (head.head_pages, head.head_missed, head.listing_runs) == (None, None, None)


def test_an_unknown_row_the_gate_keeps_keeps_the_head_paging(tmp_path: Path) -> None:
    """Page 2's one unknown row is old: it keeps the head paging when the gate keeps it, and
    counts as quiet when the gate refuses it, as the shadow reads a gated row (T338)."""
    def board() -> _Board:
        return _Board([_page(TODAY), [(OLD, "Nurse")] + _page(OLD, size=19), _page(OLD),
                       _page(OLD), _page(OLD), _page(OLD, size=5)])

    known = _known(board(), 20)
    kept, refused = board(), board()
    _scan(tmp_path, kept, head=True, known=known)
    gated = _scan(tmp_path, refused, head=True, known=known,
                  gate=lambda title, *_: "out of field" if title == "Nurse" else None)
    assert kept.offsets == [0, 20, 40, 60]
    assert refused.offsets == [0, 20, 40]
    assert gated.status == "head" and gated.postings == []


@pytest.mark.parametrize(("posted", "offsets"), [
    (OLD, [0, 20, 40]),  # the control: a readable old date is quiet
    ("", [0, 20, 40, 60, 80]),
    ("Posted sometime", [0, 20, 40, 60, 80]),
])
def test_an_unreadable_date_counts_as_fresh(
    tmp_path: Path, posted: str, offsets: list[int]
) -> None:
    board = _Board([_page(TODAY), _page(posted), _page(posted), _page(OLD), _page(OLD),
                    _page(OLD), _page(OLD, size=5)])
    snapshot = _scan(tmp_path, board, head=True, known=_known(board))
    assert board.offsets == offsets
    assert snapshot.status == "head"


def test_a_censored_root_is_read_unsplit(tmp_path: Path) -> None:
    """The control is T351's own test: the same tenant, listed in full, splits by facet."""
    tenant = _Tenant(_planted())
    snapshot = _scan(tmp_path, tenant, head=True, known=tenant.ids())
    # Every row known and old: pages 1 and 2 are both quiet.
    assert [body["appliedFacets"] for body in tenant.bodies] == [{}, {}]
    assert [body["offset"] for body in tenant.bodies] == [0, 20]
    assert (snapshot.status, snapshot.head_scan) == ("head", True)
    assert (snapshot.board_reported_total, snapshot.board_total_censored) == (None, None)
    assert snapshot.error is None


def test_a_head_that_did_not_drain_is_partial_and_still_a_head_scan(tmp_path: Path) -> None:
    over_budget = _quiet_after_a_fresh_page()
    snapshot = _scan(tmp_path, over_budget, head=True, known=_known(over_budget, 3), budget=0)
    assert (snapshot.status, snapshot.head_scan) == ("partial", True)
    assert "detail budget" in (snapshot.error or "")

    failing = _quiet_after_a_fresh_page()
    failing.fail_offset = 20
    snapshot = _scan(tmp_path, failing, head=True, known=_known(failing))
    assert (snapshot.status, snapshot.head_scan) == ("partial", True)
    assert snapshot.listed_ids == frozenset(f"JR{n}" for n in range(20))
    assert snapshot.board_reported_total is None


def test_a_failed_head_still_reads_as_a_head_scan(tmp_path: Path) -> None:
    board = _quiet_after_a_fresh_page()
    board.fail_offset = 0
    snapshot = _scan(tmp_path, board, head=True, known=_known(board))
    assert (snapshot.status, snapshot.head_scan) == ("failed", True)


def test_a_head_that_met_the_listings_end_short_of_its_total_did_not_drain(
    tmp_path: Path,
) -> None:
    """Codex round 1: the board states 80 and ends after 19 fresh rows, before the stop rule.
    The control is the same listing stating its true 19, which drained."""
    states = {}
    for stated in (80, 19):
        board = _Board([_page(TODAY, size=19)], stated=stated)
        snapshot = _scan(tmp_path, board, head=True, known=_known(board))
        states[stated] = (snapshot.status, "incomplete listing" in (snapshot.error or ""))
    assert states == {80: ("partial", True), 19: ("head", False)}


def test_a_repeated_page_is_the_wrap_not_a_quiet_page(tmp_path: Path) -> None:
    """Codex round 1: page 1 quiet, then page 1 again. The control is a second quiet page that is
    a real one, which ends the head cleanly on the same request."""
    repeated = _Board([_page(OLD)] * 4, repeat_from=20)
    snapshot = _scan(tmp_path, repeated, head=True, known=_known(repeated))
    assert repeated.offsets == [0, 20]
    assert snapshot.status == "partial" and "added no new postings" in (snapshot.error or "")

    real = _Board([_page(OLD)] * 4)
    assert _scan(tmp_path, real, head=True, known=_known(real)).status == "head"
    assert real.offsets == [0, 20]


def test_a_head_that_met_a_censored_listings_end_did_not_drain(tmp_path: Path) -> None:
    """Codex verification round: `total` reads the censor and no facets recover a size, so neither
    full-listing note fires; the head ran into the censored end before its stop. The control is
    the same listing uncensored, which the head read to its true end."""
    states = {}
    for stated in (2000, 59):
        board = _Board([_page(TODAY), _page(TODAY), _page(TODAY, size=19)], stated=stated)
        snapshot = _scan(tmp_path, board, head=True, known=_known(board))
        states[stated] = (snapshot.status, "censored listing's end" in (snapshot.error or ""))
    assert states == {2000: ("partial", True), 59: ("head", False)}
