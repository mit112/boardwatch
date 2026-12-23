"""T368: the slate cut's groups and its stable order. Expected slates are hand-read off each
case's rows (in the comments), never the module's own sort."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from boardwatch.rank.role_gate import RoleVerdict
from boardwatch.rank.slate_order import (
    IN_BAND,
    NEW,
    NEW_POSTED_LATE,
    OLD,
    OPEN,
    RECENT,
    REST,
    age_band,
    cut_group,
    judged_group,
    seniority_first_cut,
    slate_part,
)


@pytest.mark.parametrize(
    ("decision", "fit", "group"),
    [
        ("eligible", "yes", IN_BAND),
        ("eligible", "unclear", OPEN),
        ("eligible", None, OPEN),
        ("eligible", "no", REST),
        ("uncertain", "yes", REST),
        ("ineligible", "yes", REST),
        (None, "yes", REST),
        (None, None, REST),
    ],
)
def test_each_reading_falls_in_its_group(decision: str | None, fit: str | None, group: int) -> None:
    assert cut_group(decision, fit) == group


@pytest.mark.parametrize(
    ("role", "group"),
    [("in_field", IN_BAND), ("uncertain", REST), ("out_of_field", REST),
     # The gate did not run (no taxonomy), or a file from before T425 recorded no role.
     ("unmeasured", IN_BAND), (None, IN_BAND)],
)
def test_a_title_the_role_gate_holds_in_review_is_never_in_band(
    role: RoleVerdict | None, group: int
) -> None:
    assert cut_group("eligible", "yes", role) == group


def test_an_unread_title_gives_its_slot_to_an_open_in_field_lead() -> None:
    # Run 3037's shape: 1 is a "Delivery Expert" the judge read eligible and in band, 2 an in-field
    # lead with no level reading, 3 an in-field lead read above band.
    ids = [1, 2, 3]
    decisions = {1: "eligible", 2: "eligible", 3: "eligible"}
    seniority = {1: "yes", 2: "unclear", 3: "no"}
    roles: dict[int, RoleVerdict] = {1: "uncertain", 2: "in_field", 3: "in_field"}
    assert seniority_first_cut(ids, decisions, seniority, roles, 1, {}) == {2}
    # Both remaining leads would reach review; ranker order decides between them.
    assert seniority_first_cut(ids, decisions, seniority, roles, 2, {}) == {2, 1}


def test_in_band_then_open_then_the_rest_with_ranker_order_inside_each_group() -> None:
    ids = [1, 2, 3, 4, 5, 6]
    decisions = {1: "eligible", 2: "eligible", 3: "uncertain", 4: "eligible", 5: "eligible"}
    seniority = {1: "no", 2: "unclear", 3: "yes", 4: "yes", 6: "yes"}
    # Groups: 1 rest, 2 open, 3 rest, 4 in band, 5 open (no reading), 6 rest (no decision).
    # Order: 4 | 2, 5 | 1, 3, 6.
    assert seniority_first_cut(ids, decisions, seniority, {}, 1, {}) == {4}
    assert seniority_first_cut(ids, decisions, seniority, {}, 3, {}) == {4, 2, 5}
    assert seniority_first_cut(ids, decisions, seniority, {}, 4, {}) == {4, 2, 5, 1}


def test_a_slate_as_large_as_the_survivors_keeps_every_one() -> None:
    ids = [7, 8]
    assert seniority_first_cut(ids, {}, {}, {}, 2, {}) == {7, 8}
    assert seniority_first_cut(ids, {}, {}, {}, 5, {}) == {7, 8}


def test_with_no_readings_the_cut_is_the_rankers_prefix() -> None:
    assert seniority_first_cut([9, 3, 5, 1], {}, {}, {}, 2, {}) == {9, 3}


@pytest.mark.parametrize(
    ("decision", "fit", "group"),
    [
        ("eligible", "yes", IN_BAND),
        ("eligible", "unclear", OPEN),
        ("eligible", None, OPEN),
        # Nobody has asked the judge yet: at the cut this is REST, before the judge it is open.
        (None, None, OPEN),
        (None, "yes", OPEN),
        ("eligible", "no", REST),
        # After an effort switch the reading stands and the decision does not; the hold still acts.
        (None, "no", REST),
        ("uncertain", "yes", REST),
        ("ineligible", None, REST),
    ],
)
def test_the_ranker_reads_a_standing_reading_into_its_group(
    decision: str | None, fit: str | None, group: int
) -> None:
    assert judged_group(decision, fit) == group


NOW = datetime(2026, 12, 23, 9, 0)


@pytest.mark.parametrize(
    ("found", "posted", "band"),
    [
        (0, 0, NEW),
        (7, 8, NEW),
        (2, None, NEW),  # no date: nothing says it is old
        (2, 30, NEW),
        (2, 31, NEW_POSTED_LATE),  # found this week, on the employer's site for a month
        (8, 8, RECENT),
        (30, 90, RECENT),
        (31, None, OLD),
    ],
)
def test_a_job_is_new_by_the_day_it_was_found(found: int, posted: int | None, band: int) -> None:
    posted_at = None if posted is None else NOW - timedelta(days=posted)
    assert age_band(NOW - timedelta(days=found), posted_at, NOW, new_days=7) == band


def test_the_parts_run_new_then_cleared_this_month_then_the_backlog() -> None:
    """T489, over leads as (tier, reading, age). Each line of the list goes before the next one."""
    lines = [
        [(0, IN_BAND, NEW), (0, OPEN, NEW), (1, IN_BAND, NEW), (1, OPEN, NEW)],
        [(1, IN_BAND, NEW_POSTED_LATE), (0, OPEN, NEW_POSTED_LATE)],
        [(0, IN_BAND, RECENT), (1, IN_BAND, RECENT)],
        # The backlog. A lead read above level is not lifted for being new.
        [(0, IN_BAND, OLD), (1, OPEN, RECENT), (1, OPEN, OLD), (0, REST, NEW), (1, REST, NEW)],
        [(2, OPEN, NEW), (2, OPEN, NEW_POSTED_LATE)],
        [(2, OPEN, RECENT), (2, OPEN, OLD), (2, REST, NEW)],
        [(3, IN_BAND, NEW)],
        [(3, OPEN, OLD)],
    ]
    parts = [{slate_part(*lead) for lead in line} for line in lines]
    assert all(max(a) <= min(b) for a, b in zip(parts, parts[1:], strict=False))
    # New and new-but-posted-long-ago differ only in tiers 0 and 1; every other line is one part.
    assert [len(p) for p in parts] == [1] * len(lines)
    assert max(parts[0]) < min(parts[1]) and max(parts[1]) < min(parts[2]) < min(parts[3])


def test_the_cut_keeps_a_new_lead_before_an_older_one_of_a_better_group() -> None:
    """T489. 1 and 2 are cleared and old, 3 is new with no level reading, 4 is new and read above
    level. The slot goes to 3; 4 goes after every lead that would reach the apply list."""
    ids = [1, 2, 3, 4]
    decisions = dict.fromkeys(ids, "eligible")
    seniority = {1: "yes", 2: "yes", 4: "no"}
    ages = {1: OLD, 2: RECENT, 3: NEW, 4: NEW}
    assert seniority_first_cut(ids, decisions, seniority, {}, 1, ages) == {3}
    assert seniority_first_cut(ids, decisions, seniority, {}, 3, ages) == {1, 2, 3}


def test_the_cut_keeps_the_new_parts_apart_and_never_lifts_a_rest_lead() -> None:
    """T489. 1 is cleared and new but posted long ago, 2 is new with no level reading: 2 first. 3 and
    4 are read above level, 3 old and ranked above the new 4: ranker order decides, not age."""
    ids = [1, 2, 3, 4]
    decisions = dict.fromkeys(ids, "eligible")
    seniority = {1: "yes", 3: "no", 4: "no"}
    ages = {1: NEW_POSTED_LATE, 2: NEW, 3: OLD, 4: NEW}
    assert seniority_first_cut(ids, decisions, seniority, {}, 1, ages) == {2}
    assert seniority_first_cut(ids, decisions, seniority, {}, 3, ages) == {1, 2, 3}


def test_the_cut_puts_a_job_cleared_tonight_and_found_this_month_before_an_older_one() -> None:
    """T489. The ranker had 1 (cleared, 60 days) above 2 (unread, 10 days); the judge clears 2. 3 is
    found this month too, with no level reading: it is not cleared, so 1 goes before it."""
    decisions = dict.fromkeys([1, 2, 3], "eligible")
    ages = {1: OLD, 2: RECENT, 3: RECENT}
    order = [3, 1, 2]
    assert seniority_first_cut(order, decisions, {1: "yes", 2: "yes"}, {}, 1, ages) == {2}
    assert seniority_first_cut(order, decisions, {1: "yes", 2: "yes"}, {}, 2, ages) == {1, 2}
