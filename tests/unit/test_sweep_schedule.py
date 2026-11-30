"""T340/T348: which armed boards list in full tonight (`scan/sweep.py`).

The expected slots are worked out by hand from the rule in `sweep_slots`' docstring: boards laid end
to end in company-id order, cut into `nights` equal lengths, each placed by its midpoint.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from boardwatch.core.settings import Settings
from boardwatch.scan.sweep import (
    BoardWindow,
    armed_providers,
    night_of,
    released_after,
    sweep_nights_by_provider,
    sweep_slots,
)

URL = "https://api.smartrecruiters.com/v1/companies/acme/postings?limit=100&offset=0"
SWEPT = datetime(2026, 12, 1, 10, 0)
NIGHT = night_of(SWEPT)


def test_each_night_carries_an_equal_share_of_the_pages() -> None:
    # Fourteen one-page boards over seven nights: two a night, by id order.
    slots = sweep_slots([(i, 1) for i in range(1, 15)], 7)
    assert [slots[i] for i in range(1, 15)] == [0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6]


def test_two_boards_that_each_fill_a_night_never_share_one() -> None:
    # 40 pages in all, 10 a night. The giants (ids 2 and 3, 10 pages each) sit side by side in id
    # order. Midpoints 2.5, 10, 20, 27.5, 32.5, 37.5 fall in nights 0, 1, 2, 2, 3, 3.
    slots = sweep_slots([(1, 5), (2, 10), (3, 10), (4, 5), (5, 5), (6, 5)], 4)
    assert slots == {1: 0, 2: 1, 3: 2, 4: 2, 5: 3, 6: 3}
    assert slots[2] != slots[3]


def test_a_board_with_no_recorded_pages_counts_as_one() -> None:
    assert sweep_slots([(1, 0), (2, 1)], 2) == {1: 0, 2: 1}


def test_a_cost_that_moves_shifts_only_the_boards_beside_a_cut() -> None:
    before = sweep_slots([(i, 1) for i in range(1, 15)], 7)
    after = sweep_slots([(1, 2), *((i, 1) for i in range(2, 15))], 7)
    moved = {i for i in before if before[i] != after[i]}
    assert moved and all(abs(before[i] - after[i]) == 1 for i in moved)


def _window(**update: object) -> BoardWindow:
    base = {"board_url": URL, "gate_key": "k", "released_through": SWEPT + timedelta(days=2),
            "swept_through": SWEPT}
    return BoardWindow(**{**base, **update})  # type: ignore[arg-type]


def _decide(window: BoardWindow | None, night: int, *, slot: int = 3, guarded: bool = False,
            undrained: bool = False, undrained_last: bool = False, url: str = URL,
            gate: str = "k") -> datetime | None:
    return released_after(window, board_url=url, gate_key=gate, night=night, slot=slot, nights=7,
                          guarded=guarded, sweep_undrained=undrained,
                          undrained_last=undrained_last)


def test_an_off_night_lists_from_a_day_before_the_last_drained_listing() -> None:
    # NIGHT % 7 is the slot of the night the board swept; three nights on is not its slot.
    assert _decide(_window(), NIGHT + 3, slot=NIGHT % 7) == SWEPT + timedelta(days=1)


@pytest.mark.parametrize(("case", "kwargs"), [
    ("no row yet", {"window": None}),
    ("another board URL", {"url": URL + "&x=1"}),
    ("another listing gate", {"gate": "other"}),
    ("its empty guard fired", {"guarded": True}),
    ("its empty guard fired, right after a sweep that did not drain",
     {"guarded": True, "undrained": True, "undrained_last": True}),
    ("its newest full listing did not drain", {"undrained": True}),
])
def test_a_board_lists_in_full_when_its_window_cannot_be_trusted(
    case: str, kwargs: dict[str, object]
) -> None:
    window = kwargs.pop("window", _window())
    assert _decide(window, NIGHT + 3, slot=NIGHT % 7, **kwargs) is None, case  # type: ignore[arg-type]


def test_its_sweep_night_lists_in_full_once() -> None:
    slot = (NIGHT + 3) % 7
    assert _decide(_window(), NIGHT + 3, slot=slot) is None
    # Swept earlier tonight (a second pass the same UTC day): the window, not another sweep.
    tonight = SWEPT + timedelta(days=3)
    swept_tonight = _window(released_through=tonight, swept_through=tonight)
    assert _decide(swept_tonight, NIGHT + 3, slot=slot) == tonight - timedelta(days=1)


def test_an_overdue_sweep_lists_in_full_off_its_night() -> None:
    # The slot came and went on NIGHT + 7 without a sweep (no run that night); NIGHT + 8 is not
    # the slot.
    assert _decide(_window(), NIGHT + 6, slot=NIGHT % 7) == SWEPT + timedelta(days=1)
    assert _decide(_window(), NIGHT + 8, slot=NIGHT % 7) is None


def test_only_a_catalogued_provider_is_armed(tmp_path: Path) -> None:
    off = Settings(data_dir=tmp_path, config_dir=tmp_path)
    settings = off.model_copy(update={
        "head_scan_providers": ("smartrecruiters", "workday", "typo"), "full_sweep_nights": 5,
    })
    assert armed_providers(settings) == {"smartrecruiters"}
    assert sweep_nights_by_provider(settings) == {"smartrecruiters": 5}
    assert armed_providers(off) == frozenset()


def test_a_due_sweep_waits_one_night_after_a_full_listing_that_did_not_drain() -> None:
    """A board whose sweep keeps failing still finds what is new every other night: the night
    after an undrained full listing lists a window, and the night after that retries the sweep."""
    off_night, slot = NIGHT + 3, NIGHT % 7
    window = SWEPT + timedelta(days=1)
    assert _decide(_window(), off_night, slot=slot, undrained=True, undrained_last=True) == window
    assert _decide(_window(), off_night, slot=slot, undrained=True) is None
    # Its sweep night and its overdue night alike.
    assert _decide(_window(), NIGHT + 7, slot=slot, undrained=True, undrained_last=True) == window
    assert _decide(_window(), NIGHT + 8, slot=slot, undrained=True, undrained_last=True) == window
