"""notify.lane_kept_none: a lane that found jobs and kept none says so (T492).

The numbers are from the stored funnels: run 3092, run 3009 and the JSON-LD lane's worst day.
"""

from __future__ import annotations

import pytest

from boardwatch.lanes.outcomes import ACQUISITION_OUTCOMES
from boardwatch.notify.lane_kept_none import lanes_that_kept_none
from boardwatch.reports.run_funnel import LaneReport


def _lane(name: str, skipped: dict[str, int] | None = None, **counts: int) -> LaneReport:
    resolved = counts.get("body_inline", 0) + counts.get("body_fetched", 0)
    return LaneReport(
        name=name,
        counts={outcome: counts.get(outcome, 0) for outcome in ACQUISITION_OUTCOMES},
        attempted=sum(counts.values()),
        resolved=resolved,
        is_silent_outage=False,
        admitted=(),
        refused=(),
        persisted_new=(),
        skipped=skipped or {},
    )


def test_run_3092_would_have_said_so() -> None:
    [alert] = lanes_that_kept_none([_lane("hiringcafe", not_attemptable=3604)])
    assert "lane hiringcafe: found 3,604 jobs and kept none" in alert
    assert "not_attemptable 3,604" in alert


def test_the_alert_names_where_the_jobs_went_when_the_lane_knows() -> None:
    lane = _lane(
        "hiringcafe", {"duplicate": 604, "no_title": 0, "no_readable_board": 3000},
        not_attemptable=3604, fetch_gone=2,
    )
    [alert] = lanes_that_kept_none([lane])
    assert "(fetch_gone 2, duplicate 604, no_readable_board 3,000)" in alert


def test_every_lane_is_asked_and_each_is_named() -> None:
    alerts = lanes_that_kept_none([
        _lane("linkedin", fetch_refused=290),
        _lane("indeed", body_inline=491, not_attemptable=499),
        _lane("jobapps", extracted_empty=20_896),
    ])
    assert [alert.split(":")[0] for alert in alerts] == ["lane linkedin", "lane jobapps"]


@pytest.mark.parametrize(
    "lane",
    [
        _lane("hiringcafe", body_inline=655, not_attemptable=2907),  # run 3009
        _lane("hiringcafe", body_inline=1, not_attemptable=3603),
        _lane("jsonld", fetch_gone=1, extracted_empty=12, not_attemptable=13),  # run 431
        _lane("jsonld"),
    ],
)
def test_a_lane_that_kept_one_or_had_a_handful_to_try_is_quiet(lane: LaneReport) -> None:
    assert lanes_that_kept_none([lane]) == []


def test_the_floor_is_fifty_jobs() -> None:
    assert lanes_that_kept_none([_lane("linkedin", fetch_refused=49)]) == []
    assert len(lanes_that_kept_none([_lane("linkedin", fetch_refused=50)])) == 1
