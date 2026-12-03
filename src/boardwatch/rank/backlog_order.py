"""T367 step 1: the order the gate backlog sends its candidates in, by the value model's P(good).

The backlog judges `gate.backlog_budget` of thousands of unjudged postings a night. Its existing
order (`gate_judge._backlog`) sends a posting a judge ever read `eligible` first, then the newest.
On eight nightlies of T366's shadow the model's own top picks were predicted 57-91% good while
the batch the existing order sent came back 12-39% good, and the model's prediction for the batch
actually sent was within 6 points of what the judge answered on every night (D-730).

Armed, the order is:

    1. every candidate a judge ever read `eligible`, in the existing order: the re-key recovery.
       In steady state there are at most about ten; after a re-key there are thousands, and they
       take the budget exactly as before;
    2. an exploration share of the budget left after them, rounded down, drawn uniformly at
       random from the other candidates with a fixed seed: the control. Its good rate estimates
       what the backlog holds without the model, so the model's gain is measured every night
       rather than read off its own picks;
    3. every other candidate by P(good), highest first, the existing order breaking ties; a
       candidate with no score (no current version to read) goes last, in the existing order.

The order decides only WHEN a posting is judged. It never becomes, changes or counts as a verdict
or an abstain, and a candidate it leaves unsent is simply a candidate again next run.
"""

from __future__ import annotations

import random
from collections.abc import Collection, Mapping, Sequence

EVER_ELIGIBLE = "ever_eligible"
EXPLORE = "explore"
MODEL = "model"


def value_order(
    posting_ids: Sequence[int],
    ever_eligible: Collection[int],
    scores: Mapping[int, float],
    *,
    budget: int,
    exploration_share: float,
    seed: int,
) -> list[tuple[int, str]]:
    """`posting_ids` (the existing order) reordered as above, each with why it sits where it does.
    The same inputs and seed give the same order."""
    reserved = [p for p in posting_ids if p in ever_eligible]
    rest = [p for p in posting_ids if p not in ever_eligible]
    room = max(0, budget - len(reserved))
    explore = random.Random(seed).sample(rest, min(len(rest), int(exploration_share * room)))
    drawn = set(explore)
    position = {p: i for i, p in enumerate(posting_ids)}
    by_model = sorted(
        (p for p in rest if p not in drawn),
        key=lambda p: (p not in scores, -scores.get(p, 0.0), position[p]),
    )
    return (
        [(p, EVER_ELIGIBLE) for p in reserved]
        + [(p, EXPLORE) for p in explore]
        + [(p, MODEL) for p in by_model]
    )
