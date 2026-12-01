"""T340 slice 5: the arming report's pure parts (`reports/arming.py`).

Expected values are worked by hand from the rules the module states (the midpoint stagger, a
night is a UTC date, a week is 7 nights, the 10% bar), never by re-running the module.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from boardwatch.reports.arming import (
    FunnelRun,
    Night,
    Stagger,
    closure_check,
    funnel_nights,
    funnel_run,
    nights_of,
    stagger,
)
from boardwatch.store.sweep_queries import ProviderRun


def test_the_stagger_sums_each_nights_pages_by_the_midpoint_rule() -> None:
    """Pages 10, 0 (counts as 1), 30, 20 laid end to end (61) and cut in 3: midpoints 5, 10.5,
    26 and 51 fall in nights 0, 0, 1 and 2."""
    s = stagger([(1, 10), (2, 0), (3, 30), (4, 20)], 3)
    assert s == Stagger(
        nights=3, boards=4, pages=61, night_pages=(11, 30, 20), night_boards=(2, 1, 1),
        largest_board=30,
    )
    assert s.heaviest is not None and round(s.heaviest, 4) == round(30 * 3 / 61, 4)


def test_a_provider_with_no_boards_has_no_heaviest_night() -> None:
    assert stagger([], 7).heaviest is None


def _run(run_id: int, at: datetime, *, pages: int | None = None, closed: int = 0) -> ProviderRun:
    return ProviderRun(
        run_id=run_id, started_at=at, provider="workday", boards=2, full=2, window=0, head=0,
        failed=0, listing_pages=pages, fetch_requests=None, request_seconds=None, new=1,
        closed=closed,
    )


def test_two_runs_on_one_utc_date_are_one_night() -> None:
    """A night is the UTC date of `started_at` (D-722): 10:00 and 23:14 share one, 00:30 the next
    day starts another. A NULL page count beside a real one sums to the real one; all NULL stays
    NULL (absent, never zero)."""
    nights = nights_of([
        _run(2, datetime(2026, 11, 29, 23, 14), pages=5, closed=3),
        _run(1, datetime(2026, 11, 29, 10, 0), closed=4),
        _run(3, datetime(2026, 11, 30, 0, 30)),
    ])
    assert [(n.night, n.runs, n.boards, n.listing_pages, n.closed) for n in nights] == [
        (date(2026, 11, 29), (1, 2), 4, 5, 7),
        (date(2026, 11, 30), (3,), 2, None, 0),
    ]


def _nights(first: date, closed: list[int]) -> list[Night]:
    return [
        Night(night=first + timedelta(days=i), runs=(i,), boards=1, full=1, window=0, head=0,
              failed=0, listing_pages=None, fetch_requests=None, request_seconds=None, new=0,
              closed=c)
        for i, c in enumerate(closed)
    ]


# Three baseline weeks of 100, 120 and 100 closures (14 + 2 a night, and so on), 11-10 to 11-30.
BASELINE = [14] * 6 + [16] + [17] * 6 + [18] + [14] * 6 + [16]


def test_unarmed_the_baseline_weeks_end_at_the_latest_night() -> None:
    check = closure_check(_nights(date(2026, 11, 10), BASELINE), None)
    assert [(w.first, w.nights, w.closed) for w in check.baseline] == [
        (date(2026, 11, 10), 7, 100), (date(2026, 11, 17), 7, 120), (date(2026, 11, 24), 7, 100),
    ]
    assert check.armed_week is None and check.change is None and check.within_bar is None
    # 100 -> 120 is +20%, 120 -> 100 is -16.7%: the larger is what the count moves unarmed.
    assert check.baseline_spread is not None and round(check.baseline_spread, 4) == 0.2


def test_the_armed_week_waits_for_its_seventh_night() -> None:
    armed = date(2026, 12, 1)
    six = _nights(date(2026, 11, 10), BASELINE + [15] * 6)
    assert closure_check(six, armed).armed_week is None
    seven = _nights(date(2026, 11, 10), BASELINE + [15] * 6 + [20])
    check = closure_check(seven, armed)
    assert check.armed_week is not None
    assert (check.armed_week.first, check.armed_week.nights, check.armed_week.closed) == (
        armed, 7, 110,
    )
    # The baseline is the three weeks BEFORE the armed night, not the latest three.
    assert [w.first for w in check.baseline] == [
        date(2026, 11, 10), date(2026, 11, 17), date(2026, 11, 24),
    ]


def test_exactly_ten_percent_is_within_the_bar_and_eleven_is_not() -> None:
    """110 against 100 is +10% (in floating point 0.10000000000000009, which a float compare
    would fail); 111 is +11%; 90 is -10%."""
    armed = date(2026, 12, 1)
    for last, within in ((20, True), (21, False)):
        check = closure_check(_nights(date(2026, 11, 10), BASELINE + [15] * 6 + [last]), armed)
        assert check.within_bar is within, last
    check = closure_check(_nights(date(2026, 11, 10), BASELINE + [12] * 6 + [18]), armed)
    assert check.armed_week is not None and check.armed_week.closed == 90
    assert check.within_bar is True


def test_a_baseline_week_without_a_night_is_not_measurable() -> None:
    """No nightly ran in the week before arming: 0 closures there is no measurement, so there is
    no change and no verdict, rather than an infinite rise."""
    armed = date(2026, 12, 1)
    nights = [n for n in _nights(date(2026, 11, 10), BASELINE + [15] * 7)
              if not date(2026, 11, 24) <= n.night < armed]
    check = closure_check(nights, armed)
    assert check.baseline[-1].nights == 0
    assert check.change is None and check.within_bar is None


def test_the_baseline_spread_counts_a_fall_as_well_as_a_rise() -> None:
    """Weeks of 100, 120 and 60: the fall of 50% is larger than the rise of 20%."""
    falls = [14] * 6 + [16] + [17] * 6 + [18] + [8] * 6 + [12]
    check = closure_check(_nights(date(2026, 11, 10), falls), None)
    assert [w.closed for w in check.baseline] == [100, 120, 60]
    assert check.baseline_spread is not None and round(check.baseline_spread, 4) == 0.5


def test_an_armed_week_without_a_night_is_not_measurable() -> None:
    """No nightly ran in the armed week (an outage), and the next night came after it: 0 closures
    there is no measurement, never a fall of 100%."""
    armed = date(2026, 12, 1)
    nights = _nights(date(2026, 11, 10), BASELINE + [0] * 7 + [9])
    nights = [n for n in nights if not armed <= n.night < armed + timedelta(days=7)]
    check = closure_check(nights, armed)
    assert check.armed_week is not None and check.armed_week.nights == 0
    assert check.change is None and check.within_bar is None


def test_a_week_that_missed_a_night_is_not_compared() -> None:
    """Codex round 1: night 7 of the armed week missed and night 8 ran. Its closures land on night
    8, outside the week, so the six-night week reads low; no verdict, not a fail."""
    armed = date(2026, 12, 1)
    nights = _nights(date(2026, 11, 10), BASELINE + [15] * 6 + [0] + [40])
    nights = [n for n in nights if n.night != armed + timedelta(days=6)]
    check = closure_check(nights, armed)
    assert check.armed_week is not None and check.armed_week.nights == 6
    assert check.change is None and check.within_bar is None


def test_a_baseline_of_no_closures_is_decided_in_integers() -> None:
    """0 against 0 is within the bar and 1 against 0 is not; the percentage change is undefined."""
    armed = date(2026, 12, 1)
    quiet = [0] * 21
    for last, within in ((0, True), (1, False)):
        check = closure_check(_nights(date(2026, 11, 10), quiet + [0] * 6 + [last]), armed)
        assert check.change is None
        assert check.within_bar is within, last


def test_a_funnel_artifact_gives_the_scan_time_and_the_dead_slots() -> None:
    at = datetime(2026, 11, 30, 10, 0)
    artifact = {
        "stage_durations": [
            {"name": "projection", "seconds": 1.0}, {"name": "scan", "seconds": 2151.6},
        ],
        "liveness": {"instrumented": True, "checked": 199, "dead": 51},
    }
    assert funnel_run(7, at, artifact) == FunnelRun(7, at, 2151.6, 199, 51)


def test_what_an_artifact_does_not_carry_stays_absent() -> None:
    """No artifact, a run that skipped liveness (`instrumented` False) and a malformed count all
    read None, never 0: a missing reading must not look like a night with no dead slots."""
    at = datetime(2026, 11, 30, 10, 0)
    assert funnel_run(7, at, None) == FunnelRun(7, at, None, None, None)
    uninstrumented = {"stage_durations": [{"name": "scan", "seconds": 5}],
                      "liveness": {"instrumented": False, "checked": 0, "dead": 0}}
    assert funnel_run(7, at, uninstrumented) == FunnelRun(7, at, 5.0, None, None)
    malformed = {
        "stage_durations": "x", "liveness": {"instrumented": True, "checked": True, "dead": "3"},
    }
    assert funnel_run(7, at, malformed) == FunnelRun(7, at, None, None, None)
    false_seconds = {"stage_durations": [{"name": "scan", "seconds": False}]}
    assert funnel_run(7, at, false_seconds) == FunnelRun(7, at, None, None, None)


def test_funnel_nights_sum_a_nights_runs_and_count_the_artifacts_read() -> None:
    nights = funnel_nights([
        FunnelRun(2, datetime(2026, 11, 29, 23, 14), 2114.0, 199, 43),
        FunnelRun(1, datetime(2026, 11, 29, 10, 0), 2100.0, 196, 49),
        FunnelRun(3, datetime(2026, 11, 30, 10, 0), None, None, None),
    ])
    assert [(n.night, n.runs, n.artifacts, n.scan_seconds, n.liveness_checked, n.liveness_dead)
            for n in nights] == [
        (date(2026, 11, 29), (1, 2), 2, 4214.0, 395, 92),
        (date(2026, 11, 30), (3,), 0, None, None, None),
    ]
