"""T397: `status_change_fields`, the one reading of a status change's date and stage that the web
route and `track status --at` share. Days are local calendar days, so the assertions read every
stamp back through the local zone; nothing here depends on which zone the machine is in."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from boardwatch.store.applications import (
    INTERVIEW_STAGES,
    StatusChangeError,
    status_change_fields,
)

NOW = datetime(2026, 12, 4, 17, 0)  # naive UTC, as the store keeps it


def _day(moment: datetime) -> str:
    return moment.replace(tzinfo=UTC).astimezone().date().isoformat()


def test_no_day_leaves_the_stamp_to_the_writer() -> None:
    assert status_change_fields(to_status="rejected", day=None, stage=None,
                                submitted_at=None, now=NOW) == (None, None)


def test_today_is_now() -> None:
    occurred, _ = status_change_fields(to_status="rejected", day=_day(NOW), stage=None,
                                       submitted_at=None, now=NOW)
    assert occurred == NOW


def test_an_earlier_day_is_stamped_on_that_day() -> None:
    day = _day(NOW - timedelta(days=5))
    occurred, _ = status_change_fields(to_status="rejected", day=day, stage=None,
                                       submitted_at=NOW - timedelta(days=9), now=NOW)
    assert occurred is not None and _day(occurred) == day


def test_an_answer_on_the_day_of_submission_never_precedes_the_submission() -> None:
    """Noon would read before an evening submission: the stamp moves up to it. Mutation
    watched failing: no clamp (the answer sorts before the application it answers)."""
    submitted = NOW - timedelta(days=2)
    local = submitted.replace(tzinfo=UTC).astimezone()
    evening = local.replace(hour=23, minute=30).astimezone(UTC).replace(tzinfo=None)
    occurred, _ = status_change_fields(to_status="rejected", day=_day(evening), stage=None,
                                       submitted_at=evening, now=NOW)
    assert occurred is not None and occurred >= evening


@pytest.mark.parametrize("stage", INTERVIEW_STAGES)
def test_each_catalog_stage_rides_on_a_move_to_interviewing(stage: str) -> None:
    assert status_change_fields(to_status="interviewing", day=None, stage=stage,
                                submitted_at=None, now=NOW) == (None, {"stage": stage})


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        ({"to_status": "rejected", "day": "2026-12-06", "stage": None}, "in the future"),
        ({"to_status": "rejected", "day": "2026-11-01", "stage": None}, "before the application"),
        ({"to_status": "rejected", "day": "yesterday", "stage": None}, "not a date"),
        ({"to_status": "interviewing", "day": None, "stage": "Onsite"}, "stage must be one of"),
        ({"to_status": "offer", "day": None, "stage": "final"}, "only with a move to"),
    ],
)
def test_what_the_ledger_cannot_hold_is_refused(kwargs: dict[str, str | None], why: str) -> None:
    with pytest.raises(StatusChangeError, match=why):
        status_change_fields(**kwargs, submitted_at=datetime(2026, 11, 20, 12), now=NOW)  # type: ignore[arg-type]
