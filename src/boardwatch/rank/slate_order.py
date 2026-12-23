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

**New jobs first (T489, owner 2026-12-23).** A job is new by the day it was FOUND, never by the day
it was posted: `PAGE_NEW_DAYS` on the page, `SLATE_NEW_DAYS` for the slate, the cut and the backlog
judge. One found now that was posted long ago (a board just added brings hundreds) follows the
other new ones. `slate_part` cuts the ranker's list into parts, and the order inside a part is the
order above. No part moves a tier 2 or 3 lead before a tier 0 or 1 lead, which `_slate_size` relies
on, and a lead already read above level or not eligible is never lifted for being new.

Only the slate's membership is chosen here. The size is `_slate_size`'s, and the delivered leads
keep ranker order. Nothing here becomes, changes or counts as a verdict or an abstain: a lead that
loses its slot is beyond the cut, gets no `seen` row, and ranks again next run with its readings.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from boardwatch.rank.leveling import FieldTier
from boardwatch.rank.role_gate import RoleVerdict, has_software_word

IN_BAND = 0
OPEN = 1
REST = 2

PAGE_NEW_DAYS = 3
SLATE_NEW_DAYS = 7
#: A cleared job found longer ago than this is on the page's list of older jobs, and takes a slate
#: place only when no newer job wants it.
RECENT_DAYS = 30
#: Posted longer ago than this, a job is not news on the day it is found.
LATE_POSTED_DAYS = 30

NEW = 0
NEW_POSTED_LATE = 1
RECENT = 2
OLD = 3


def age_band(
    first_seen: datetime, posted_at: datetime | None, now: datetime, *, new_days: int
) -> int:
    """`NEW`, `NEW_POSTED_LATE`, `RECENT` or `OLD`, by when the job was found. A job with no posting
    date is `NEW`: nothing says it is old."""
    found = now - first_seen
    if found > timedelta(days=RECENT_DAYS):
        return OLD
    if found > timedelta(days=new_days):
        return RECENT
    if posted_at is not None and now - posted_at > timedelta(days=LATE_POSTED_DAYS):
        return NEW_POSTED_LATE
    return NEW


def slate_part(tier: int, judged: int, age: int) -> int:
    """The part of the ranker's list a lead sits in, lowest first. In tiers 0 and 1: new (0), new
    but posted long ago (1), cleared and recent (2), all others (3). Tiers 2 and 3 follow, each with
    its own new leads first."""
    new = age <= NEW_POSTED_LATE and judged != REST
    if tier > 1:
        return 2 * tier + (0 if new else 1)
    if new:
        return age
    return 2 if judged == IN_BAND and age == RECENT else 3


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


def cut_key(group: int, age: int) -> tuple[int, int]:
    """The survivor's place at the cut, ranker order deciding between equals: the ranker's own parts
    (T489), then the group. Every survivor counts as decided here: the judge has read it."""
    return slate_part(0, group, age), group


def seniority_first_cut(
    posting_ids: Sequence[int],
    decisions: Mapping[int, str | None],
    seniority: Mapping[int, str],
    roles: Mapping[int, RoleVerdict],
    slate_size: int,
    ages: Mapping[int, int],
) -> frozenset[int]:
    """The `slate_size` survivors the slate keeps. `posting_ids` is in ranker order; the order is
    stable inside each group, so ranker order decides between two leads in the same group. `ages`
    holds each survivor's `age_band`."""
    order = sorted(
        range(len(posting_ids)),
        key=lambda i: (
            cut_key(
                cut_group(
                    decisions.get(posting_ids[i]),
                    seniority.get(posting_ids[i]),
                    roles.get(posting_ids[i]),
                ),
                ages.get(posting_ids[i], OLD),
            ),
            i,
        ),
    )
    return frozenset(posting_ids[i] for i in order[:slate_size])
