"""Which armed boards list in full tonight, and how the rest list (T340, T348, D-721).

Pure: the coordinator hands in what the store says, and nothing here reads or writes it. An armed
board lists in full (a sweep, the only listing that may close postings) when any of these holds,
and otherwise lists only what was released since its last drained listing, less a day (a window,
SmartRecruiters), or only its head (a head scan, Workday and Oracle HCM: `head_scan`, three more
rules):

- it has no `board_windows` row, or its row was written for another board URL or another listing
  gate (a gate that rejects less must see the rows the old one discarded unstored);
- its last `complete` board scan was refused by the empty guard: the T334 drain counts consecutive
  guarded scans, and a window cannot see an empty board, so it stays on sweeps while the guard
  fires;
- a sweep is due: tonight is its sweep night and it has not swept tonight, its last sweep is
  `nights` or more nights old, or its newest full listing ended `partial` or `failed` (what that
  sweep deferred may be older than any window reaches). A due sweep is NOT taken the night right
  after a full listing that did not drain: that night lists a window, so a board whose sweep keeps
  failing (a board deadline on a long listing) still finds what is new every other night.

A night is the UTC date of the run's own `started_at`, so a resumed run (T353) keeps its night
across midnight: `reopen_run` never moves that column.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from boardwatch.core.settings import Settings

#: The providers that have a head or window listing. A closed catalog: a provider joins it only
#: once its head or window listing is built.
HEAD_SCAN_PROVIDERS: frozenset[str] = frozenset({"oraclehcm", "smartrecruiters", "workday"})

#: The providers in HEAD_SCAN_PROVIDERS whose listing between sweeps is a `releasedAfter` window
#: (`released_after`); every other one reads its head (`head_scan`).
WINDOW_PROVIDERS: frozenset[str] = frozenset({"smartrecruiters"})

#: How far before the last drained listing a window starts. SmartRecruiters' `releasedDate` was at
#: most 1.0 day before boardwatch first stored the posting on 3,287 postings (T348, 2026-11-26), and
#: that lag includes up to a day between scans, so the lag to public visibility is under it.
WINDOW_OVERLAP = timedelta(days=1)


@dataclass(frozen=True)
class BoardWindow:
    """One `board_windows` row: the start of the run whose listing of this board last drained, and
    of the run whose FULL listing last drained, under the board URL and gate they were read with."""

    board_url: str
    gate_key: str
    released_through: datetime
    swept_through: datetime


def armed_providers(settings: Settings) -> frozenset[str]:
    """The configured providers that have a head scan. Any other name arms nothing."""
    return frozenset(settings.head_scan_providers) & HEAD_SCAN_PROVIDERS


def sweep_nights_by_provider(settings: Settings) -> dict[str, int]:
    """Each armed provider's `full_sweep_nights`: how old its boards' last sweep may be."""
    return {provider: settings.full_sweep_nights for provider in armed_providers(settings)}


def night_of(started_at: datetime) -> int:
    return started_at.date().toordinal()


def sweep_slots(costs: Sequence[tuple[int, int]], nights: int) -> dict[int, int]:
    """Each board's sweep night, `0 .. nights - 1`, from `(company_id, pages)` pairs.

    The boards are laid end to end in company-id order, each as long as its pages (a board with no
    recorded pages counts as one), and cut into `nights` equal lengths; a board sweeps on the night
    its midpoint falls in. So each night carries about 1/nights of the provider's pages, two boards
    that each fill a night never share one, and a cost that moves shifts only the boards next to a
    cut by one night (the overdue rule covers a board that moves later).
    """
    ordered = sorted((company_id, max(1, pages)) for company_id, pages in costs)
    total = sum(pages for _, pages in ordered)
    slots: dict[int, int] = {}
    before = 0
    for company_id, pages in ordered:
        slots[company_id] = (2 * before + pages) * nights // (2 * total)
        before += pages
    return slots


def released_after(
    window: BoardWindow | None,
    *,
    board_url: str,
    gate_key: str,
    night: int,
    slot: int,
    nights: int,
    guarded: bool,
    sweep_undrained: bool,
    undrained_last: bool,
) -> datetime | None:
    """None when the board lists in full tonight; otherwise the lower bound of its window.

    `sweep_undrained`: the board's newest full listing ended `partial` or `failed`.
    `undrained_last`: that listing is also its newest scan of any kind.
    """
    usable = _usable(window, board_url, gate_key, guarded)
    if usable is None:
        return None
    if _sweep_due(usable, night, slot, nights, sweep_undrained) and not undrained_last:
        return None
    return usable.released_through - WINDOW_OVERLAP


def head_scan(
    window: BoardWindow | None,
    *,
    board_url: str,
    gate_key: str,
    night: int,
    slot: int,
    nights: int,
    guarded: bool,
    sweep_undrained: bool,
    undrained_last: bool,
    holds_open: bool,
    listing_runs: int | None,
) -> bool:
    """Whether the board lists only its head tonight (T340, T338's stop rule); False lists it in
    full. Every rule of `released_after`, and three that only a head scan needs, because it stops
    on quiet pages, so it reads nothing past a run's old tail and needs a known set to be quiet:

    - the store holds no open postings of the board (`holds_open` False);
    - its latest full enumeration listed 2+ newest-first date runs, or recorded no count
      (`listing_runs` None: a facet split has no single order, D-715);
    - its last drained listing is older than last night: the first scan after a missed night.

    Each is a due sweep, so the night right after a full listing that did not drain still reads
    the head (D-722's alternation).
    """
    usable = _usable(window, board_url, gate_key, guarded)
    if usable is None:
        return False
    due = (
        _sweep_due(usable, night, slot, nights, sweep_undrained)
        or not holds_open
        or listing_runs is None
        or listing_runs >= 2
        or night - night_of(usable.released_through) >= 2
    )
    return not due or undrained_last


def _usable(
    window: BoardWindow | None, board_url: str, gate_key: str, guarded: bool
) -> BoardWindow | None:
    """None when the board lists in full whatever else holds: while its empty guard fires, and
    when it has no row read under this board URL and listing gate."""
    if guarded or window is None or (window.board_url, window.gate_key) != (board_url, gate_key):
        return None
    return window


def _sweep_due(
    window: BoardWindow, night: int, slot: int, nights: int, sweep_undrained: bool
) -> bool:
    swept = night_of(window.swept_through)
    return (
        sweep_undrained or night - swept >= nights or (slot == night % nights and swept < night)
    )
