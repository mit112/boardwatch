"""A soft alert for every lane that found jobs this run and kept none of them (T492).

Not `AcquisitionTally.is_silent_outage`, which leaves out what the lane saw and never requested.
That exclusion is right for its own question and it is what hid this fault: from 2026-12-11
hiring.cafe stopped naming the employer's board, so all 3,000 to 5,000 jobs a run were "seen and not
requested", nothing had failed, and 13 runs kept zero without a word.

A lane that raised has no report and has its own error line. It never sets `fatal`: the run's other
sources are real.
"""

from __future__ import annotations

from collections.abc import Sequence

from boardwatch.reports.run_funnel import LaneReport

#: Below this many jobs found, keeping none is an ordinary day. Measured over every stored funnel to
#: 2026-12-23: the JSON-LD lane, which tries a handful of links, kept none on 13 of 120 runs and had
#: at most 26 to try; no run of a lane that searches found fewer than 50.
LANE_KEPT_NONE_FLOOR = 50


def lanes_that_kept_none(lanes: Sequence[LaneReport]) -> list[str]:
    """One alert for each lane at or over the floor whose `resolved` is zero, with where its jobs
    went: the skips by cause where the lane tells them apart, else its outcome counts."""
    alerts = []
    for lane in lanes:
        if lane.resolved or lane.attempted < LANE_KEPT_NONE_FLOOR:
            continue
        went = dict(lane.counts)
        if lane.skipped:
            del went["not_attemptable"]
            went.update(lane.skipped)
        where = ", ".join(f"{name} {count:,}" for name, count in went.items() if count)
        alerts.append(
            f"lane {lane.name}: found {lane.attempted:,} jobs and kept none ({where}); "
            "its source may have changed"
        )
    return alerts
