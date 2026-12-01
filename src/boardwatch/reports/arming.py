"""T340's arming report (plan v2 item 8): per head-scan provider, whether its sweep stagger spreads
the pages evenly, and what its nightly listings cost and close before and after it was armed.

Pure: `cli/arming_cmd.py` reads the store (`store/sweep_queries.py`) and hands the rows in.

A night is the UTC date of a run's `started_at` (D-722), so two nightly runs on one date are one
night. A provider's armed night is its first nightly run that read any board by window or head.
A week is 7 consecutive nights, compared only when a nightly ran on every one of them: the closure
check compares the week from the armed night with the week before it, and passes when that change
is no larger than the largest week-to-week change among the weeks before (D-727: the owner's
criterion, replacing T340's 10%, which those weeks' own moves of up to 45% made blind). The
fleet's liveness dead slots are reported over the same weeks, the ticket's "real cost of N".
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from fractions import Fraction
from typing import TypeVar

from boardwatch.scan.sweep import sweep_slots
from boardwatch.store.sweep_queries import ProviderRun

_N = TypeVar("_N", int, float)

WEEK_NIGHTS = 7
#: Weeks reported before the armed night (before the next night while not armed).
BASELINE_WEEKS = 3


@dataclass(frozen=True)
class Stagger:
    """How `scan/sweep.sweep_slots` spreads a provider's sweeps over its `nights`, by the pages of
    each board's latest complete nightly listing (a board with none counts as one page)."""

    nights: int
    boards: int
    pages: int
    night_pages: tuple[int, ...]
    night_boards: tuple[int, ...]
    largest_board: int

    @property
    def heaviest(self) -> float | None:
        """The heaviest night's pages against an even share (1.0 is perfectly even)."""
        return None if not self.pages else max(self.night_pages) * self.nights / self.pages


def stagger(costs: Sequence[tuple[int, int]], nights: int) -> Stagger:
    pages = {company_id: max(1, p) for company_id, p in costs}
    slots = sweep_slots(costs, nights)
    night_pages = [0] * nights
    night_boards = [0] * nights
    for company_id, slot in slots.items():
        night_pages[slot] += pages[company_id]
        night_boards[slot] += 1
    return Stagger(
        nights=nights,
        boards=len(pages),
        pages=sum(pages.values()),
        night_pages=tuple(night_pages),
        night_boards=tuple(night_boards),
        largest_board=max(pages.values(), default=0),
    )


@dataclass(frozen=True)
class Night:
    """One night's nightly runs of one provider, summed. NULL sums stay NULL (absent, not zero)."""

    night: date
    runs: tuple[int, ...]
    boards: int
    full: int
    window: int
    head: int
    failed: int
    listing_pages: int | None
    fetch_requests: int | None
    request_seconds: float | None
    new: int
    closed: int
    reopened: int
    reopened_full: int  # on boards listed in full that night (`ProviderRun.reopened_full`)


def nights_of(rows: Sequence[ProviderRun]) -> list[Night]:
    """`rows` of ONE provider, grouped by night, oldest first."""
    by_night: dict[date, list[ProviderRun]] = {}
    for row in sorted(rows, key=lambda r: r.run_id):
        by_night.setdefault(row.started_at.date(), []).append(row)
    return [
        Night(
            night=night,
            runs=tuple(r.run_id for r in group),
            boards=sum(r.boards for r in group),
            full=sum(r.full for r in group),
            window=sum(r.window for r in group),
            head=sum(r.head for r in group),
            failed=sum(r.failed for r in group),
            listing_pages=_sum_present([r.listing_pages for r in group]),
            fetch_requests=_sum_present([r.fetch_requests for r in group]),
            request_seconds=_sum_present([r.request_seconds for r in group]),
            new=sum(r.new for r in group),
            closed=sum(r.closed for r in group),
            reopened=sum(r.reopened for r in group),
            reopened_full=sum(r.reopened_full for r in group),
        )
        for night, group in sorted(by_night.items())
    ]


@dataclass(frozen=True)
class Week:
    first: date
    nights: int  # nights in it with a nightly run; 0 means nothing was measured
    closed: int
    new: int
    listing_pages: int | None


@dataclass(frozen=True)
class ClosureCheck:
    armed: date | None
    baseline: tuple[Week, ...]  # oldest first; the last ends the night before `armed`
    armed_week: Week | None  # the week from `armed`, once its last night has run

    @property
    def change(self) -> float | None:
        """The armed week's closures against the week before arming."""
        ratio = self._armed_ratio()
        return None if ratio is None else float(ratio)

    @property
    def baseline_spread(self) -> float | None:
        """The largest week-to-week change between consecutive baseline weeks: what the closure
        count moves by with nothing armed."""
        spread = self._spread()
        return None if spread is None else float(spread)

    @property
    def within_spread(self) -> bool | None:
        """The owner's arming criterion (D-727): the armed week's change against the week before
        is no larger than the largest the baseline moved by with nothing armed. Exact (rational),
        so a change equal to the spread is within it."""
        ratio, spread = self._armed_ratio(), self._spread()
        return None if ratio is None or spread is None else abs(ratio) <= spread

    def _armed_ratio(self) -> Fraction | None:
        if self.armed_week is None or not self.baseline:
            return None
        return _change(self.baseline[-1], self.armed_week)

    def _spread(self) -> Fraction | None:
        changes = [
            abs(c)
            for a, b in zip(self.baseline, self.baseline[1:], strict=False)
            if (c := _change(a, b)) is not None
        ]
        return max(changes, default=None)


def closure_check(
    nights: Sequence[Night], armed: date | None, latest: date | None = None
) -> ClosureCheck:
    """`armed` None: the baseline weeks end at `latest` (the latest nightly of any provider, so
    every provider and the dead slots read the same weeks; this provider's latest night when not
    given), and nothing is compared."""
    latest = latest or max((n.night for n in nights), default=None)
    if latest is None:
        return ClosureCheck(armed=armed, baseline=(), armed_week=None)
    anchor = armed if armed is not None else latest + timedelta(days=1)
    baseline = tuple(
        _week(nights, anchor - timedelta(days=WEEK_NIGHTS * k))
        for k in range(BASELINE_WEEKS, 0, -1)
    )
    armed_week = None
    if armed is not None and latest >= armed + timedelta(days=WEEK_NIGHTS - 1):
        armed_week = _week(nights, armed)
    return ClosureCheck(armed=armed, baseline=baseline, armed_week=armed_week)


@dataclass(frozen=True)
class FunnelRun:
    """What one nightly run's funnel artifact says the whole fleet cost: the scan stage's seconds,
    and how many shortlisted leads the liveness stage checked and found dead (the slots T340's
    delayed closures would cost). None: no artifact, or the artifact does not carry it."""

    run_id: int
    started_at: datetime
    scan_seconds: float | None
    liveness_checked: int | None
    liveness_dead: int | None


def funnel_run(
    run_id: int, started_at: datetime, artifact: Mapping[str, object] | None
) -> FunnelRun:
    if artifact is None:
        return FunnelRun(run_id, started_at, None, None, None)
    stages = artifact.get("stage_durations")
    scan = None
    for stage in stages if isinstance(stages, list) else []:
        if isinstance(stage, dict) and stage.get("name") == "scan":
            scan = stage.get("seconds")
    liveness = artifact.get("liveness")
    instrumented = isinstance(liveness, dict) and liveness.get("instrumented") is True
    return FunnelRun(
        run_id,
        started_at,
        float(scan) if isinstance(scan, int | float) and not isinstance(scan, bool) else None,
        _count_of(liveness, "checked") if instrumented else None,
        _count_of(liveness, "dead") if instrumented else None,
    )


@dataclass(frozen=True)
class FunnelNight:
    night: date
    runs: tuple[int, ...]
    artifacts: int  # runs whose artifact carried a scan time: fewer than `runs` is a gap, not a 0
    scan_seconds: float | None
    liveness_checked: int | None
    liveness_dead: int | None
    liveness_runs: int  # runs whose artifact carried a liveness reading


def funnel_nights(runs: Sequence[FunnelRun]) -> list[FunnelNight]:
    """Grouped by night (the UTC date of `started_at`), oldest first; NULL sums stay NULL."""
    by_night: dict[date, list[FunnelRun]] = {}
    for run in sorted(runs, key=lambda r: r.run_id):
        by_night.setdefault(run.started_at.date(), []).append(run)
    return [
        FunnelNight(
            night=night,
            runs=tuple(r.run_id for r in group),
            artifacts=sum(r.scan_seconds is not None for r in group),
            scan_seconds=_sum_present([r.scan_seconds for r in group]),
            liveness_checked=_sum_present([r.liveness_checked for r in group]),
            liveness_dead=_sum_present([r.liveness_dead for r in group]),
            liveness_runs=sum(r.liveness_dead is not None for r in group),
        )
        for night, group in sorted(by_night.items())
    ]


def funnel_night_dict(night: FunnelNight) -> dict[str, object]:
    return {**asdict(night), "night": night.night.isoformat()}


@dataclass(frozen=True)
class DeadWeek:
    first: date
    nights: int  # nights in it whose artifacts carried a liveness reading
    dead: int


@dataclass(frozen=True)
class DeadCheck:
    """The fleet's liveness dead slots per week, around one provider's armed night: the T340
    ticket's "real cost of N" (a closure a sweep delays reaches the shortlist and is withheld as
    dead). Fleet-wide, because the liveness stage is. A week missing a reading is not compared."""

    baseline: tuple[DeadWeek, ...]
    armed_week: DeadWeek | None

    @property
    def change(self) -> float | None:
        if self.armed_week is None or not self.baseline:
            return None
        before, after = self.baseline[-1], self.armed_week
        if before.nights < WEEK_NIGHTS or after.nights < WEEK_NIGHTS or not before.dead:
            return None
        return after.dead / before.dead - 1


def dead_check(
    fleet: Sequence[FunnelNight], armed: date | None, latest: date | None = None
) -> DeadCheck:
    """The same weeks as `closure_check` (give both the same `latest`), read from the fleet's
    funnel nights. A night is read only when every run on it carried a liveness reading: a
    second run's missing artifact must not make the night read low."""
    latest = latest or max((n.night for n in fleet), default=None)
    if latest is None:
        return DeadCheck(baseline=(), armed_week=None)
    anchor = armed if armed is not None else latest + timedelta(days=1)

    def week(first: date) -> DeadWeek:
        end = first + timedelta(days=WEEK_NIGHTS)
        read = [
            n for n in fleet
            if first <= n.night < end and n.runs and n.liveness_runs == len(n.runs)
        ]
        return DeadWeek(first, len(read), sum(n.liveness_dead or 0 for n in read))

    baseline = tuple(
        week(anchor - timedelta(days=WEEK_NIGHTS * k)) for k in range(BASELINE_WEEKS, 0, -1)
    )
    armed_week = None
    if armed is not None and latest >= armed + timedelta(days=WEEK_NIGHTS - 1):
        armed_week = week(armed)
    return DeadCheck(baseline=baseline, armed_week=armed_week)


@dataclass(frozen=True)
class ProviderArming:
    provider: str
    configured: bool  # named in `head_scan_providers` now
    stagger: Stagger
    closures: ClosureCheck
    dead: DeadCheck
    nights: tuple[Night, ...]


def to_dict(report: ProviderArming) -> dict[str, object]:
    closures = report.closures
    return {
        "provider": report.provider,
        "configured": report.configured,
        "stagger": {**asdict(report.stagger), "heaviest": report.stagger.heaviest},
        "closures": {
            "armed": None if closures.armed is None else closures.armed.isoformat(),
            "baseline": [_week_dict(w) for w in closures.baseline],
            "armed_week": None if closures.armed_week is None else _week_dict(closures.armed_week),
            "change": closures.change,
            "baseline_spread": closures.baseline_spread,
            "within_spread": closures.within_spread,
        },
        "liveness_dead": {
            "baseline": [{**asdict(w), "first": w.first.isoformat()} for w in report.dead.baseline],
            "armed_week": None if report.dead.armed_week is None else {
                **asdict(report.dead.armed_week), "first": report.dead.armed_week.first.isoformat()
            },
            "change": report.dead.change,
        },
        "nights": [{**asdict(n), "night": n.night.isoformat()} for n in report.nights],
    }


def _week(nights: Sequence[Night], first: date) -> Week:
    end = first + timedelta(days=WEEK_NIGHTS)
    inside = [n for n in nights if first <= n.night < end]
    return Week(
        first=first,
        nights=len(inside),
        closed=sum(n.closed for n in inside),
        new=sum(n.new for n in inside),
        listing_pages=_sum_present([n.listing_pages for n in inside]),
    )


def _week_dict(week: Week) -> dict[str, object]:
    return {**asdict(week), "first": week.first.isoformat()}


def _complete(week: Week) -> bool:
    """A week missing a night is not compared: a missed night's closures land on the next night,
    which may fall in the next week, so the short week reads low."""
    return week.nights == WEEK_NIGHTS


def _change(before: Week, after: Week) -> Fraction | None:
    if not (_complete(before) and _complete(after)) or not before.closed:
        return None
    return Fraction(after.closed, before.closed) - 1


def _count_of(block: object, key: str) -> int | None:
    value = block.get(key) if isinstance(block, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _sum_present(values: Sequence[_N | None]) -> _N | None:
    present = [v for v in values if v is not None]
    return sum(present[1:], present[0]) if present else None
