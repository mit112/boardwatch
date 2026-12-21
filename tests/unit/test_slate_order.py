"""T368: the slate cut's groups and its stable order. Expected slates are hand-read off each
case's rows (in the comments), never the module's own sort."""

from __future__ import annotations

import pytest

from boardwatch.rank.role_gate import RoleVerdict
from boardwatch.rank.slate_order import (
    IN_BAND,
    OPEN,
    REST,
    cut_group,
    judged_group,
    seniority_first_cut,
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
    assert seniority_first_cut(ids, decisions, seniority, roles, 1) == {2}
    # Both remaining leads would reach review; ranker order decides between them.
    assert seniority_first_cut(ids, decisions, seniority, roles, 2) == {2, 1}


def test_in_band_then_open_then_the_rest_with_ranker_order_inside_each_group() -> None:
    ids = [1, 2, 3, 4, 5, 6]
    decisions = {1: "eligible", 2: "eligible", 3: "uncertain", 4: "eligible", 5: "eligible"}
    seniority = {1: "no", 2: "unclear", 3: "yes", 4: "yes", 6: "yes"}
    # Groups: 1 rest, 2 open, 3 rest, 4 in band, 5 open (no reading), 6 rest (no decision).
    # Order: 4 | 2, 5 | 1, 3, 6.
    assert seniority_first_cut(ids, decisions, seniority, {}, 1) == {4}
    assert seniority_first_cut(ids, decisions, seniority, {}, 3) == {4, 2, 5}
    assert seniority_first_cut(ids, decisions, seniority, {}, 4) == {4, 2, 5, 1}


def test_a_slate_as_large_as_the_survivors_keeps_every_one() -> None:
    ids = [7, 8]
    assert seniority_first_cut(ids, {}, {}, {}, 2) == {7, 8}
    assert seniority_first_cut(ids, {}, {}, {}, 5) == {7, 8}


def test_with_no_readings_the_cut_is_the_rankers_prefix() -> None:
    assert seniority_first_cut([9, 3, 5, 1], {}, {}, {}, 2) == {9, 3}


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
