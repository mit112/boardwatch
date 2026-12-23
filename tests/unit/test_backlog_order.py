"""T367 step 1: the backlog's value order. Expected orders are hand-read off each case (in the
comments), never the module's own sort."""

from __future__ import annotations

import pytest

from boardwatch.rank.backlog_order import EVER_ELIGIBLE, EXPLORE, MODEL, NEW, value_order

IDS = [10, 11, 12, 13, 14, 15, 16, 17, 18, 19]
SCORES = {p: (p - 10) / 10 for p in IDS}  # 19 scores highest, 10 lowest


def _order(**kwargs: object) -> list[tuple[int, str]]:
    args: dict[str, object] = {
        "ever_eligible": set(), "scores": SCORES, "budget": 4, "exploration_share": 0.0,
        "seed": 7,
    }
    args.update(kwargs)
    return value_order(IDS, **args)  # type: ignore[arg-type]


def test_with_no_exploration_the_model_orders_by_p_good() -> None:
    assert _order() == [(p, MODEL) for p in [19, 18, 17, 16, 15, 14, 13, 12, 11, 10]]


def test_ever_eligible_candidates_come_first_in_the_existing_order() -> None:
    ordered = _order(ever_eligible={15, 11})
    assert ordered[:2] == [(11, EVER_ELIGIBLE), (15, EVER_ELIGIBLE)]
    assert [p for p, _ in ordered[2:]] == [19, 18, 17, 16, 14, 13, 12, 10]


@pytest.mark.parametrize(
    ("budget", "share", "reserved", "drawn"),
    [
        (4, 0.5, set(), 2),  # 0.5 * 4
        (5, 0.5, set(), 2),  # 0.5 * 5 = 2.5, rounded down
        (6, 0.5, {10, 11}, 2),  # 0.5 * (6 - 2)
        (4, 0.5, {10, 11, 12, 13, 14}, 0),  # the ever-eligible fill the budget
        (40, 1.0, set(), 10),  # more room than candidates: every candidate is drawn
        (4, 0.0, set(), 0),
    ],
)
def test_the_exploration_draw_is_the_share_of_the_room_left_rounded_down(
    budget: int, share: float, reserved: set[int], drawn: int
) -> None:
    ordered = _order(budget=budget, exploration_share=share, ever_eligible=reserved)
    assert sum(1 for _, why in ordered if why == EXPLORE) == drawn
    # The draw sits right after the reserved candidates, so the budget reaches it first.
    whys = [why for _, why in ordered]
    assert whys == [EVER_ELIGIBLE] * len(reserved) + [EXPLORE] * drawn + [MODEL] * (
        len(IDS) - len(reserved) - drawn
    )


def test_every_candidate_appears_once() -> None:
    ordered = _order(budget=6, exploration_share=0.5, ever_eligible={12})
    assert sorted(p for p, _ in ordered) == IDS


def test_the_draw_is_reproducible_for_a_seed_and_moves_with_it() -> None:
    first = _order(budget=8, exploration_share=0.5, seed=3)
    assert _order(budget=8, exploration_share=0.5, seed=3) == first
    draws = {
        tuple(p for p, why in _order(budget=8, exploration_share=0.5, seed=s) if why == EXPLORE)
        for s in range(10)
    }
    assert len(draws) > 1


def test_the_draw_is_not_the_models_top_picks() -> None:
    """Uniform, not by score: over many seeds a low-scored candidate is drawn too."""
    drawn = {
        p for s in range(50)
        for p, why in _order(budget=4, exploration_share=0.5, seed=s) if why == EXPLORE
    }
    assert {10, 11} & drawn


def test_ties_keep_the_existing_order_and_unscored_candidates_go_last() -> None:
    scores = {10: 0.5, 11: 0.9, 12: 0.5, 14: 0.9}
    ordered = value_order(
        [10, 11, 12, 13, 14], set(), scores, budget=3, exploration_share=0.0, seed=1
    )
    assert [p for p, _ in ordered] == [11, 14, 10, 12, 13]


def test_new_candidates_come_before_all_others_best_first_and_use_the_room() -> None:
    """T489. 12 is new and was once cleared: it is new. Room for the draw: 0.5 * (6 - 2 - 1) = 1."""
    ordered = _order(budget=6, exploration_share=0.5, ever_eligible={12, 15}, new={10, 12})
    assert ordered[:3] == [(12, NEW), (10, NEW), (15, EVER_ELIGIBLE)]
    assert [why for _, why in ordered[3:]] == [EXPLORE] + [MODEL] * 6
    assert sorted(p for p, _ in ordered) == IDS
