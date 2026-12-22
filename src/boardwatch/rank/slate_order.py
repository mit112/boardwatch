"""How the judge's current readings order the slate: the ranker's order inside a tier (T449) and
which post-gate survivors the slate cut keeps (T368).

**The ranker (T449).** The backlog judges postings the slate cannot reach, and a cleared one was
then ranked by score alone inside its tier, beside leads already read above band. On the 2026-12-21
store 737 postings read eligible and in band passed every filter and waited, while the first 120
places held 38 of them and 35 leads read above band. `judged_group` is the order inside a tier: in
band first, then what is open (unread, or a level the judge could not tell), then what the judge has
already not cleared. An unread lead is OPEN here, not REST: the ranker runs before the judge, so it
is a lead nobody has asked about yet, where at the cut a missing reading means the judge failed.

**The cut (T368).**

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

One kind of unread title is not demoted (T473): a title that plainly says new grad and carries a
software word ("Large Language Model Inference System Engineer Graduate"). `unread_entry_title`
picks it out. The gate backlog judges those first, and one the judge cleared ranks in the first tier
and is grouped by the judge alone. The lane split still files it in `_review`, so a person reads the
title before anything is sent.

Only the slate's membership is chosen here. The size is `_slate_size`'s, and the delivered leads
keep ranker order. Nothing here becomes, changes or counts as a verdict or an abstain: a lead that
loses its slot is beyond the cut, gets no `seen` row, and ranks again next run with its readings.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from boardwatch.rank.leveling import FieldTier
from boardwatch.rank.role_gate import RoleVerdict, has_software_word

IN_BAND = 0
OPEN = 1
REST = 2


def unread_entry_title(
    role: RoleVerdict, title: str, entry_tier: FieldTier | None, field: str | None
) -> bool:
    """Whether this is a new-grad software title the role gate could not read (T473)."""
    return (
        role == "uncertain"
        and entry_tier is not None
        and entry_tier.states_entry(title)
        and has_software_word(title, field)
    )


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


def judged_group(decision: str | None, seniority_fit: str | None) -> int:
    """The posting's place inside its ranker tier, from readings that stood before this run:
    `IN_BAND`, `OPEN` or `REST`. A `no` counts without a current decision, because an effort switch
    leaves a seniority reading standing (T155) and the lane split still holds the lead by it."""
    if seniority_fit == "no" or decision in ("uncertain", "ineligible"):
        return REST
    return IN_BAND if decision == "eligible" and seniority_fit == "yes" else OPEN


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
