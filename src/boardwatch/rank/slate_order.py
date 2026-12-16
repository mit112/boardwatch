"""T368: which post-gate survivors the slate cut keeps, read against the judge's current readings.

The cut (T63) used to take the survivors in ranker order. The ranker's tiers are read before the
judge, so a lead the judge had just read above the target band took a slot and the lane split then
sent it to `_review`, while an eligible in-band lead below it waited beyond the cut. Seven nightly
replays (runs 2913-2946) moved 13 to 34 slots a night, almost all from above-band review leads to
eligible leads (D-729).

The cut now orders the survivors in three groups, ranker order deciding inside each:

    1. in band:  decision `eligible` and seniority `yes`
    2. open:     decision `eligible` and seniority `unclear` or absent
    3. the rest: seniority `no`, or a decision that is absent, `uncertain` or `ineligible`, or a
       title the role gate reads as `uncertain` or `out_of_field` (T425)

The decision and the seniority reading are read together, because the two reads are keyed
differently and a `yes` alone is not an opportunity: the judge can answer `uncertain` with seniority
`yes`, and after an effort switch a lead can carry a `yes` with no current decision.

The role is read for the same reason as the seniority (T425): the lane split files a lead whose
title the gate could not read as the user's field in `_review`, whatever the judge said. The judge
reads eligibility and level, not the field, so it calls a delivery driver's job `eligible` and in
band. On run 3037 (a daytime pass, 40 slots) 24 such leads took slots while 17 eligible in-field
leads waited beyond the cut. `unmeasured` is not demoted: with no role taxonomy every lead reads so.

Only the slate's membership is chosen here. The size is `_slate_size`'s, and the delivered leads
keep ranker order. Nothing here becomes, changes or counts as a verdict or an abstain: a lead that
loses its slot is beyond the cut, gets no `seen` row, and ranks again next run with its readings.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from boardwatch.rank.role_gate import RoleVerdict

IN_BAND = 0
OPEN = 1
REST = 2


def cut_group(
    decision: str | None, seniority_fit: str | None, role: RoleVerdict | None = None
) -> int:
    """The survivor's group at the cut: `IN_BAND`, `OPEN` or `REST`. `role` is None when it was not
    recorded (a `slate-cut` file from before T425) and moves nothing then."""
    if decision != "eligible" or role in ("uncertain", "out_of_field"):
        return REST
    if seniority_fit == "yes":
        return IN_BAND
    return REST if seniority_fit == "no" else OPEN


def seniority_first_cut(
    posting_ids: Sequence[int],
    decisions: Mapping[int, str | None],
    seniority: Mapping[int, str],
    roles: Mapping[int, RoleVerdict],
    slate_size: int,
) -> frozenset[int]:
    """The `slate_size` survivors the slate keeps. `posting_ids` is in ranker order; the order is
    stable inside each group, so ranker order decides between two leads in the same group."""
    order = sorted(
        range(len(posting_ids)),
        key=lambda i: (
            cut_group(
                decisions.get(posting_ids[i]),
                seniority.get(posting_ids[i]),
                roles.get(posting_ids[i]),
            ),
            i,
        ),
    )
    return frozenset(posting_ids[i] for i in order[:slate_size])
