"""T398: `reports/outcomes.py`, whether the ranking predicts responses.

The ledgers are synthetic and built here, so every expected rate is counted by hand from the
fixture, never by re-running the report. Wilson bounds are checked against values computed by
hand from the formula (and, for 81/263, against Newcombe's 1998 published example). Each test
that defends a rule names the mutation it was watched failing against.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from boardwatch.delivery.api import QUIET_AFTER_DAYS
from boardwatch.reports import outcomes as oc
from boardwatch.reports.outcomes import Event, Record, outcomes_report, wilson

NOW = datetime(2026, 12, 4, 18, 0)


def _record(
    rid: int,
    *,
    age_days: float,
    path: tuple[tuple[str, float], ...] = (),
    score: float | None = 0.7,
    sent: bool = True,
    recorded_late_days: float = 0.0,
) -> Record:
    """An application submitted `age_days` ago whose status moved along `path`: (status, days
    after submission). Its `sent` snapshot carries `score`, unless `sent` is False."""
    submitted = NOW - timedelta(days=age_days)
    events = [Event("applied", submitted, submitted)]
    for status, after in path:
        at = submitted + timedelta(days=after)
        events.append(Event(status, at, at + timedelta(days=recorded_late_days)))
    snapshot: dict[str, Any] | None = None
    if sent:
        snapshot = {"score": score, "lane": "apply", "provider": "greenhouse", "persona": None,
                    "coverage_fraction": 0.6, "judge_verdict": "eligible",
                    "first_seen": (submitted - timedelta(days=1)).isoformat()}
    return Record(rid, path[-1][0] if path else "applied", submitted, tuple(events), snapshot)


# ---------------------------------------------------------------------------------- wilson


@pytest.mark.parametrize(
    ("k", "n", "lo", "hi"),
    [(5, 10, 0.2366, 0.7634), (0, 10, 0.0, 0.2775), (81, 263, 0.2553, 0.3662)],
)
def test_wilson_bounds_match_hand_computed_values(k: int, n: int, lo: float, hi: float) -> None:
    got = wilson(k, n)
    assert got == pytest.approx((lo, hi), abs=5e-4)


def test_the_no_response_window_is_the_applied_pages() -> None:
    assert oc.NO_RESPONSE_AFTER_DAYS == QUIET_AFTER_DAYS


# ----------------------------------------------------------------------------------- the tiers


def test_a_rejection_after_an_interview_still_reached_the_interview_tier() -> None:
    """Mutation watched failing: tiers read from the current status (`rejected` is not an
    interview)."""
    rec = _record(1, age_days=40, path=(("interviewing", 5), ("rejected", 12)))
    f = oc.fold(rec, NOW)
    assert (f.responded, f.interviewed, f.offer, f.resolved) == (True, True, False, True)
    assert f.days_to_answer == pytest.approx(5.0)


def test_in_flight_is_left_out_of_every_rate() -> None:
    """10 resolved (4 answered, 6 silent past 21 days) and 5 in flight: 4 of 10, not 4 of 15.
    Mutation watched failing: in flight counted as resolved (a silent young application read as
    a failure)."""
    records = (
        [_record(i, age_days=30, path=(("rejected", 3),)) for i in range(4)]
        + [_record(10 + i, age_days=30) for i in range(6)]
        + [_record(20 + i, age_days=5) for i in range(5)]
    )
    report = outcomes_report(records, NOW)
    assert (report["applications"], report["resolved"], report["in_flight"]) == (15, 10, 5)
    assert report["overall"]["responded"]["k"] == 4
    assert report["overall"]["responded"]["n"] == 10
    assert report["overall"]["responded"]["rate"] == pytest.approx(0.4)


def test_a_young_application_that_answered_is_resolved() -> None:
    f = oc.fold(_record(1, age_days=3, path=(("rejected", 1),)), NOW)
    assert f.resolved and f.responded


# ------------------------------------------------------------------------------ the floors


def test_no_rate_below_the_floor_only_n() -> None:
    """Nine resolved: k and n, no rate, no interval. Mutation watched failing: floor 0."""
    records = [_record(i, age_days=30, path=(("rejected", 3),)) for i in range(9)]
    responded = outcomes_report(records, NOW)["overall"]["responded"]
    assert responded == {"k": 9, "n": 9, "rate": None, "ci": None}


def test_every_printed_rate_has_its_interval() -> None:
    records = [_record(i, age_days=30, path=(("rejected", 3),) if i < 5 else ()) for i in range(10)]
    responded = outcomes_report(records, NOW)["overall"]["responded"]
    assert responded["rate"] == pytest.approx(0.5)
    assert responded["ci"] == pytest.approx([0.2366, 0.7634], abs=5e-4)


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        # 20/20 vs 0/20: intervals [0.839, 1] and [0, 0.161] do not overlap.
        ((20, 20), (0, 20), "higher"),
        ((0, 20), (20, 20), "lower"),
        # Same rates, 19 on one side: below the comparison floor.
        ((19, 19), (0, 20), "not distinguishable at this n"),
        # 12/20 vs 8/20: intervals overlap.
        ((12, 20), (8, 20), "not distinguishable at this n"),
    ],
)
def test_a_comparison_needs_twenty_a_side_and_separate_intervals(
    a: tuple[int, int], b: tuple[int, int], expected: str
) -> None:
    """Mutation watched failing: comparing point estimates (12/20 "beats" 8/20)."""
    assert oc.compare(oc.rate(*a), oc.rate(*b)) == expected


# ---------------------------------------------------------------------------- the median


def test_the_median_names_who_is_still_waiting_and_drops_catch_ups() -> None:
    """Answers after 2, 4 and 9 days; one same-day answer recorded 10 days late (a catch-up);
    two never answered. Median of 2, 4, 9 = 4; 2 still waiting; 1 catch-up excluded.
    Mutation watched failing: catch-ups kept (the median falls to 3.0)."""
    records = [
        _record(1, age_days=30, path=(("rejected", 2),)),
        _record(2, age_days=30, path=(("interviewing", 4),)),
        _record(3, age_days=30, path=(("rejected", 9),)),
        _record(4, age_days=30, path=(("rejected", 0.01),), recorded_late_days=10),
        _record(5, age_days=30),
        _record(6, age_days=3),
    ]
    assert outcomes_report(records, NOW)["days_to_answer"] == {
        "median_days": pytest.approx(4.0), "n": 3, "still_waiting": 2, "catch_up_excluded": 1,
        "timing_unknown": 0,
    }


def test_a_same_day_answer_recorded_promptly_is_not_a_catch_up() -> None:
    f = oc.fold(_record(1, age_days=30, path=(("rejected", 0.01),), recorded_late_days=1), NOW)
    assert not f.catch_up


@pytest.fixture()
def _chicago() -> Iterator[None]:
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is POSIX-only; the zone cannot be pinned here")
    before = os.environ.get("TZ")
    os.environ["TZ"] = "America/Chicago"
    time.tzset()
    yield
    if before is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = before
    time.tzset()


@pytest.mark.parametrize(
    ("submitted", "answered", "catch_up"),
    [
        # 16:30 and 21:00 CST on 10 Nov: one local day, but the answer is 11 Nov in UTC.
        (datetime(2026, 11, 10, 22, 30), datetime(2026, 11, 11, 3, 0), True),
        # 23:30 CST on 9 Nov and 01:00 CST on 10 Nov: two local days, one UTC day.
        (datetime(2026, 11, 10, 5, 30), datetime(2026, 11, 10, 7, 0), False),
    ],
)
def test_a_catch_up_is_the_same_local_day_not_the_same_utc_day(
    _chicago: None, submitted: datetime, answered: datetime, catch_up: bool
) -> None:
    """Both answers are recorded 10 days late, in Chicago. Mutation watched failing: comparing
    the UTC dates (both cases flip)."""
    events = (
        Event("applied", submitted, submitted),
        Event("rejected", answered, answered + timedelta(days=10)),
    )
    f = oc.fold(Record(1, "rejected", submitted, events, None), NOW)
    assert f.catch_up is catch_up


def test_a_re_application_does_not_inherit_the_cycle_it_replaced() -> None:
    """Applied at 0.2, offer, withdrawn, re-applied yesterday: only the new cycle counts, and it is
    in flight. Mutation watched failing: folding every event (the old offer is credited)."""
    t0 = NOW - timedelta(days=60)
    events = (
        oc.Event("applied", t0, t0, event_type="created", sent={"score": 0.2}),
        oc.Event("offer", t0 + timedelta(days=9), t0 + timedelta(days=9), from_status="applied"),
        oc.Event("withdrawn", t0 + timedelta(days=20), t0 + timedelta(days=20), from_status="offer"),
        oc.Event("applied", NOW - timedelta(days=1), NOW - timedelta(days=1),
                 from_status="withdrawn", sent={"score": 0.9}),
    )
    current = oc.cycle(events)
    assert [e.to_status for e in current] == ["applied"]
    f = oc.fold(oc.Record(1, "applied", NOW - timedelta(days=1), current, current[0].sent), NOW)
    assert (f.responded, f.offer, f.resolved, f.days_to_answer) == (False, False, False, None)


def test_an_undo_after_a_withdrawal_keeps_the_cycle_and_its_submission() -> None:
    """Group D follow-up 12. Applied 60 days ago, withdrawn by mistake, put back by Undo: the
    cycle is the original one, from the original submission, so it has resolved. Mutation watched
    failing: reading the revert as a new entry (the cycle starts at the Undo, in flight)."""
    t0 = NOW - timedelta(days=60)
    slip = t0 + timedelta(days=20)
    events = (
        oc.Event("applied", t0, t0, event_type="created"),
        oc.Event("withdrawn", slip, slip, from_status="applied"),
        oc.Event("applied", slip, slip, from_status="withdrawn", revert=True),
    )
    current = oc.cycle(events)
    assert [(e.to_status, e.occurred_at) for e in current] == [("applied", t0)]
    f = oc.fold(oc.Record(1, "applied", t0, current, None), NOW)
    assert (f.resolved, f.responded) == (True, False)


def test_a_move_from_an_answer_back_to_applied_removes_the_answer() -> None:
    """Group D follow-up 3. A rejection recorded by mistake and corrected an hour later (the
    toast's Undo, or `track status` by hand): no answer is left, so nothing responded. Mutation
    watched failing: keeping the correction as an ordinary event (responded)."""
    t0 = NOW - timedelta(days=3)
    events = (
        oc.Event("applied", t0, t0, event_type="created"),
        oc.Event("rejected", t0 + timedelta(hours=5), t0 + timedelta(hours=5),
                 from_status="applied"),
        oc.Event("applied", t0 + timedelta(hours=6), t0 + timedelta(hours=6),
                 from_status="rejected"),
    )
    current = oc.cycle(events)
    assert [e.to_status for e in current] == ["applied"]
    assert oc.fold(oc.Record(1, "applied", t0, current, None), NOW).responded is False


def test_a_correction_cancels_only_the_change_it_undoes() -> None:
    """An interview, then a mis-clicked rejection corrected back to `applied`: the interview stays.
    Mutation watched failing: a correction that resets the cycle to its entry."""
    t0 = NOW - timedelta(days=30)
    events = (
        oc.Event("applied", t0, t0, event_type="created"),
        oc.Event("interviewing", t0 + timedelta(days=4), t0 + timedelta(days=4),
                 from_status="applied"),
        oc.Event("rejected", t0 + timedelta(days=9), t0 + timedelta(days=9),
                 from_status="interviewing"),
        oc.Event("applied", t0 + timedelta(days=9), t0 + timedelta(days=9),
                 from_status="rejected"),
    )
    assert [e.to_status for e in oc.cycle(events)] == ["applied", "interviewing"]


def test_a_note_between_a_change_and_its_correction_does_not_block_it() -> None:
    """A rejection, a note, then the correction: the rejection still goes, the note stays.
    Mutation watched failing: matching only the last kept event (the note blocks the cancel)."""
    t0 = NOW - timedelta(days=3)
    events = (
        oc.Event("applied", t0, t0, event_type="created"),
        oc.Event("rejected", t0 + timedelta(hours=5), t0 + timedelta(hours=5),
                 from_status="applied"),
        oc.Event(None, t0 + timedelta(hours=5), t0 + timedelta(hours=5), event_type="note"),
        oc.Event("applied", t0 + timedelta(hours=6), t0 + timedelta(hours=6),
                 from_status="rejected", revert=True),
    )
    assert [(e.event_type, e.to_status) for e in oc.cycle(events)] == [
        ("created", "applied"), ("note", None),
    ]


def test_a_correction_never_removes_the_cycles_entry() -> None:
    """An application recorded as rejected from the start, then corrected: the entry is never
    removed (the cycle is never empty), it is rewritten as `applied` at its own date, so it
    reads exactly as an application that entered as `applied`. (Group D follow-up: the entry
    used to stay `rejected` and still read as answered.) Mutation watched failing: dropping
    the rewrite (the entry stays `rejected`, still answered)."""
    t0 = NOW - timedelta(days=3)
    events = (
        oc.Event("rejected", t0, t0, event_type="created"),
        oc.Event("applied", t0 + timedelta(hours=1), t0 + timedelta(hours=1),
                 from_status="rejected"),
    )
    current = oc.cycle(events)
    assert [(e.event_type, e.to_status, e.occurred_at) for e in current] == [("created", "applied", t0)]
    assert oc.fold(oc.Record(1, "applied", None, current, None), NOW).responded is False


@pytest.mark.parametrize("entry_status", ["rejected", "interviewing", "offer"])
def test_an_application_that_entered_as_an_answer_and_was_corrected_never_answered(
    entry_status: str,
) -> None:
    """Entered as an answer 30 days ago, corrected to `applied` an hour later: not answered,
    not interviewed, no offer, no days to an answer, and aged from the entry's date (resolved,
    past the 21-day window). Mutation watched failing: keeping the entry answer (responded,
    and for interviewing/offer the tier credited)."""
    t0 = NOW - timedelta(days=30)
    events = (
        oc.Event(entry_status, t0, t0, event_type="created"),
        oc.Event("applied", t0 + timedelta(hours=1), t0 + timedelta(hours=1),
                 from_status=entry_status),
    )
    current = oc.cycle(events)
    assert [(e.to_status, e.occurred_at) for e in current] == [("applied", t0)]
    rec = oc.Record(1, "applied", None, current, None)
    f = oc.fold(rec, NOW)
    assert (f.responded, f.interviewed, f.offer, f.resolved, f.days_to_answer) == (
        False, False, False, True, None,
    )
    report = outcomes_report([rec], NOW)
    assert report["overall"]["responded"]["k"] == 0
    assert report["overall"]["interviewed"]["k"] == 0
    assert report["overall"]["offer"]["k"] == 0
    assert report["days_to_answer"] == {
        "median_days": None, "n": 0, "still_waiting": 1,
        "catch_up_excluded": 0, "timing_unknown": 0,
    }


def test_a_later_real_answer_after_an_entry_correction_counts_normally() -> None:
    """Entered as `rejected`, corrected to `applied` a day later, then really rejected 10 days
    after the entry: responded, with the 10 days counted from the entry (not the correction).
    Mutation watched failing: the correction rewriting the start to the correction date
    (9 days), or the later rejection still reading through the entry answer."""
    t0 = NOW - timedelta(days=30)
    events = (
        oc.Event("rejected", t0, t0, event_type="created"),
        oc.Event("applied", t0 + timedelta(days=1), t0 + timedelta(days=1),
                 from_status="rejected"),
        oc.Event("rejected", t0 + timedelta(days=10), t0 + timedelta(days=10),
                 from_status="applied"),
    )
    current = oc.cycle(events)
    assert [e.to_status for e in current] == ["applied", "rejected"]
    f = oc.fold(oc.Record(1, "rejected", None, current, None), NOW)
    assert (f.responded, f.days_to_answer, f.timing_unknown) == (True, pytest.approx(10.0), False)
    assert outcomes_report([oc.Record(1, "rejected", None, current, None)], NOW)["days_to_answer"][
        "median_days"
    ] == pytest.approx(10.0)


def test_an_undo_of_an_entry_as_an_answer_rewrites_the_entry_as_applied() -> None:
    """An Undo (`revert`) of an entry recorded as `interviewing`: rewritten as `applied` at the
    entry's date, and no interview is credited. Mutation watched failing: a revert of the sole
    entry leaving the entry answer standing (interviewed)."""
    t0 = NOW - timedelta(days=30)
    events = (
        oc.Event("interviewing", t0, t0, event_type="created"),
        oc.Event("applied", t0 + timedelta(hours=1), t0 + timedelta(hours=1),
                 from_status="interviewing", revert=True),
    )
    current = oc.cycle(events)
    assert [(e.event_type, e.to_status, e.occurred_at) for e in current] == [
        ("created", "applied", t0),
    ]
    f = oc.fold(oc.Record(1, "applied", None, current, None), NOW)
    assert (f.responded, f.interviewed) == (False, False)


def test_a_note_between_an_entry_answer_and_its_correction_does_not_block_it() -> None:
    """Entered as `rejected`, a note, then the correction to `applied`: the entry is rewritten
    and the note stays. Mutation watched failing: matching only the last kept event (the note
    blocks the rewrite, so the entry still reads as answered)."""
    t0 = NOW - timedelta(days=30)
    events = (
        oc.Event("rejected", t0, t0, event_type="created"),
        oc.Event(None, t0 + timedelta(hours=1), t0 + timedelta(hours=1), event_type="note"),
        oc.Event("applied", t0 + timedelta(hours=2), t0 + timedelta(hours=2),
                 from_status="rejected", revert=True),
    )
    assert [(e.event_type, e.to_status) for e in oc.cycle(events)] == [
        ("created", "applied"), ("note", None),
    ]


def test_an_answer_on_the_creation_event_counts_but_has_no_timing() -> None:
    """An import created as `rejected`: responded, but no submission time, so it is out of the
    median and counted. Mutation watched failing: timing from the creation event (a 0-day
    answer enters the median)."""
    at = NOW - timedelta(days=5)
    rec = oc.Record(1, "rejected", None, (oc.Event("rejected", at, at, event_type="created"),), None)
    report = outcomes_report([rec], NOW)
    assert report["overall"]["responded"]["k"] == 1
    assert report["days_to_answer"]["n"] == 0
    assert report["days_to_answer"]["timing_unknown"] == 1


# --------------------------------------------------------------------------- the segments


def test_an_application_without_a_snapshot_is_unknown_on_every_dimension() -> None:
    report = outcomes_report([_record(1, age_days=30, sent=False)], NOW)
    assert report["no_snapshot"] == 1
    for name, rows in report["segments"].items():
        assert [r["segment"] for r in rows] == ["unknown"], name


def test_score_bands_are_fixed_and_the_top_is_closed() -> None:
    def band(score: float) -> str:
        rows = outcomes_report([_record(1, age_days=30, score=score)], NOW)["segments"]
        return str(rows["score band"][0]["segment"])

    assert [band(s) for s in (0.0, 0.19, 0.2, 0.79, 0.8, 1.0)] == [
        "0.0-0.2", "0.0-0.2", "0.2-0.4", "0.6-0.8", "0.8-1.0", "0.8-1.0",
    ]


def test_the_headline_compares_the_top_and_bottom_held_bands() -> None:
    """Top band 0.8-1.0: 20 of 20 answered. Bottom 0.2-0.4: 0 of 20. Distinguishable."""
    records = (
        [_record(i, age_days=30, score=0.9, path=(("rejected", 3),)) for i in range(20)]
        + [_record(100 + i, age_days=30, score=0.3) for i in range(20)]
    )
    headline = outcomes_report(records, NOW)["headline"]
    assert (headline["top"], headline["bottom"], headline["verdict"]) == (
        "0.8-1.0", "0.2-0.4", "higher",
    )
    assert "Top score band (0.8-1.0) vs bottom (0.2-0.4)" in headline["text"]


def test_the_headline_says_not_distinguishable_at_small_n() -> None:
    records = (
        [_record(i, age_days=30, score=0.9, path=(("rejected", 3),)) for i in range(5)]
        + [_record(100 + i, age_days=30, score=0.3) for i in range(5)]
    )
    headline = outcomes_report(records, NOW)["headline"]
    assert headline["verdict"] == "not distinguishable at this n"
    assert "too few for a rate" in headline["text"]


def test_a_segment_rate_is_over_its_resolved_applications_only() -> None:
    """Band 0.6-0.8: 4 answered, 6 silent past 21 days, 3 in flight: 4 of 10 with the Wilson
    interval for 4/10, [0.168, 0.687]. Band 0.2-0.4 holds 5 others, kept apart. Mutation watched
    failing: a segment's n counting its in-flight applications (4 of 13)."""
    records = (
        [_record(i, age_days=30, score=0.7, path=(("rejected", 3),)) for i in range(4)]
        + [_record(10 + i, age_days=30, score=0.7) for i in range(6)]
        + [_record(20 + i, age_days=5, score=0.7) for i in range(3)]
        + [_record(30 + i, age_days=30, score=0.3, path=(("rejected", 3),)) for i in range(5)]
    )
    rows = {r["segment"]: r for r in outcomes_report(records, NOW)["segments"]["score band"]}
    row = rows["0.6-0.8"]
    assert (row["applications"], row["in_flight"], row["resolved"]) == (13, 3, 10)
    assert (row["responded"]["k"], row["responded"]["n"]) == (4, 10)
    assert row["responded"]["rate"] == pytest.approx(0.4)
    assert row["responded"]["ci"] == pytest.approx([0.1682, 0.6873], abs=5e-4)
    assert rows["0.2-0.4"]["responded"] == {"k": 5, "n": 5, "rate": None, "ci": None}


@pytest.mark.parametrize(
    ("top", "bottom", "said", "ending"),
    [
        ((20, 20), (0, 20), ("100.0% [83.9%-100.0%] of 20", "0.0% [0.0%-16.1%] of 20"),
         "; the top band responded higher."),
        ((19, 19), (0, 20), ("100.0% [83.2%-100.0%] of 19", "0.0% [0.0%-16.1%] of 20"),
         "; not distinguishable at this n."),
        ((12, 20), (8, 20), ("60.0% [38.7%-78.1%] of 20", "40.0% [21.9%-61.3%] of 20"),
         "; not distinguishable at this n."),
    ],
)
def test_the_rendered_headline_states_both_rates_and_the_verdict(
    top: tuple[int, int], bottom: tuple[int, int], said: tuple[str, str], ending: str
) -> None:
    """Top band 0.8-1.0 and bottom 0.2-0.4, every application resolved. The intervals are the
    Wilson bounds for 20/20, 19/19, 0/20, 12/20 and 8/20 computed by hand. Mutations watched
    failing: comparing point estimates (12/20 reads "higher"); a comparison floor of 10 (19/19
    reads "higher")."""
    def band(start: int, score: float, k: int, n: int) -> list[Record]:
        return [_record(start + i, age_days=30, score=score,
                        path=(("rejected", 3),) if i < k else ()) for i in range(n)]

    records = band(0, 0.9, *top) + band(100, 0.3, *bottom)
    text = outcomes_report(records, NOW)["headline"]["text"]
    assert text == (
        "Top score band (0.8-1.0) vs bottom (0.2-0.4), among resolved applications: responded "
        f"{said[0]}, 0 in flight vs {said[1]}, 0 in flight{ending}"
    )


# ------------------------------------------------------------------------- the store read


@pytest.fixture()
def _scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    yield


def test_load_records_reads_the_ledger_and_leaves_other_statuses_out(
    _scratch: None, tmp_path: Path
) -> None:
    from sqlalchemy import insert

    from boardwatch.core.clock import utcnow
    from boardwatch.store.applications import create_application, set_application_status
    from boardwatch.store.db import ensure_schema, get_engine
    from boardwatch.store.tables import jobs

    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    with engine.begin() as conn:
        def job() -> int:
            return int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])

        applied = create_application(conn, job_id=job(), posting_version_id=None,
                                     status="applied", source="user")
        set_application_status(conn, application_id=applied, to_status="interviewing",
                               source="user")
        set_application_status(conn, application_id=applied, to_status="rejected", source="user")
        create_application(conn, job_id=job(), posting_version_id=None, status="interested",
                           source="user")
        withdrawn = create_application(conn, job_id=job(), posting_version_id=None,
                                       status="applied", source="user")
        set_application_status(conn, application_id=withdrawn, to_status="withdrawn",
                               source="user")
    with engine.connect() as conn:
        records = oc.load_records(conn)
    engine.dispose()
    assert [r.application_id for r in records] == [applied]
    assert [e.to_status for e in records[0].events] == ["applied", "interviewing", "rejected"]
    assert records[0].sent is None
    # Undated, but not an import: its creation is when it was sent.
    assert records[0].undated_import is False
    assert oc.fold(records[0], utcnow() + timedelta(days=1)).interviewed


def test_withdrawn_left_out_counts_only_sent_latest_attempts(
    _scratch: None, tmp_path: Path
) -> None:
    """Group D follow-up 16. Of four sent-or-not withdrawals two count: the first, and the last,
    whose newer attempt was never sent. The second was never sent; the third's job has a newer
    sent attempt. Mutations watched failing: dropping the `submitted_at` term (3), dropping the
    later-attempt term (3), dropping the later attempt's `submitted_at` term (1)."""
    from sqlalchemy import insert

    from boardwatch.store.applications import create_application, set_application_status
    from boardwatch.store.db import ensure_schema, get_engine
    from boardwatch.store.tables import jobs

    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    with engine.begin() as conn:
        def job() -> int:
            return int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])

        def withdrawn(job_id: int, status: str) -> None:
            app = create_application(conn, job_id=job_id, status=status, source="user")  # type: ignore[arg-type]
            set_application_status(conn, application_id=app, to_status="withdrawn",
                                   source="user")

        withdrawn(job(), "applied")
        withdrawn(job(), "interested")
        retried = job()
        withdrawn(retried, "applied")
        create_application(conn, job_id=retried, status="applied", source="user")
        # A newer attempt that was never sent does not stand in for the sent withdrawal.
        unsent_retry = job()
        withdrawn(unsent_retry, "applied")
        create_application(conn, job_id=unsent_retry, status="interested", source="user")
    with engine.connect() as conn:
        assert oc.count_withdrawn(conn) == 2
    engine.dispose()


def test_load_records_reads_an_undo_back_to_the_original_submission(
    _scratch: None, tmp_path: Path
) -> None:
    """Through the store: applied 40 days ago, withdrawn, put back with `revert=True`. The record
    the report reads is the original cycle. Mutation watched failing: `load_records` not reading
    `detail_json.revert` (the cycle restarts at the Undo)."""
    from sqlalchemy import insert

    from boardwatch.store.applications import create_application, set_application_status
    from boardwatch.store.db import ensure_schema, get_engine
    from boardwatch.store.tables import jobs

    t0 = datetime(2026, 10, 1, 12, 0)
    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    with engine.begin() as conn:
        job = int(conn.execute(insert(jobs).values(created_at=t0)).inserted_primary_key[0])
        app = create_application(conn, job_id=job, status="applied", source="user",
                                 occurred_at=t0)
        set_application_status(conn, application_id=app, to_status="withdrawn", source="web")
        set_application_status(conn, application_id=app, to_status="applied", source="web",
                               revert=True)
    with engine.connect() as conn:
        (record,) = oc.load_records(conn)
    engine.dispose()
    assert [(e.to_status, e.occurred_at) for e in record.events] == [("applied", t0)]
    assert record.submitted_at == t0


def test_the_text_output_names_every_count_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """One answer with no submission time and 3 withdrawn: the text says both, as `--json`
    does. Mutation watched failing: the median line without `timing_unknown`."""
    from rich.console import Console

    from boardwatch.cli import stats_cmd

    at = NOW - timedelta(days=5)
    imported = Record(1, "rejected", None, (Event("rejected", at, at, event_type="created"),), None)
    out = Console(record=True, width=400)
    monkeypatch.setattr(stats_cmd, "console", out)
    stats_cmd._print_outcomes(outcomes_report([imported], NOW, withdrawn=3))
    text = out.export_text()
    assert "3 withdrawn, left out." in text
    assert "1 with no submission time excluded" in text


def test_a_re_application_reads_the_snapshot_of_its_own_cycle(
    _scratch: None, tmp_path: Path
) -> None:
    """Applied with a 0.1 snapshot, withdrawn, re-applied with none: the record has no snapshot
    (segment `unknown`), never the old one. Mutation watched failing: the newest snapshot over
    every event (score band 0.0-0.2)."""
    from sqlalchemy import insert

    from boardwatch.store.applications import create_application, set_application_status
    from boardwatch.store.db import ensure_schema, get_engine
    from boardwatch.store.tables import jobs

    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    with engine.begin() as conn:
        job = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
        app = create_application(conn, job_id=job, posting_version_id=None, status="applied",
                                 source="user", detail={"sent": {"score": 0.1}})
        set_application_status(conn, application_id=app, to_status="withdrawn", source="user")
        set_application_status(conn, application_id=app, to_status="applied", source="user")
    with engine.connect() as conn:
        records = oc.load_records(conn)
    engine.dispose()
    assert [e.to_status for e in records[0].events] == ["applied"]
    assert records[0].sent is None


def test_an_import_without_a_date_has_an_unknown_start(_scratch: None, tmp_path: Path) -> None:
    """Two imports answered by a rejection: one dated 30 days back (8 days to the answer), one
    with no date, so its start is the import time. Only the dated one is in the median.
    Mutation watched failing: reading the import time as the submission (a 0-day answer enters
    the median and it falls to 4.0)."""
    from sqlalchemy import insert

    from boardwatch.core.clock import utcnow
    from boardwatch.store.applications import create_application, set_application_status
    from boardwatch.store.db import ensure_schema, get_engine
    from boardwatch.store.tables import jobs

    now = utcnow()
    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    with engine.begin() as conn:
        def job() -> int:
            return int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])

        dated = create_application(conn, job_id=job(), posting_version_id=None,
                                   status="applied", source="import",
                                   occurred_at=now - timedelta(days=30))
        set_application_status(conn, application_id=dated, to_status="rejected", source="user",
                               occurred_at=now - timedelta(days=22))
        undated = create_application(conn, job_id=job(), posting_version_id=None,
                                     status="applied", source="import")
        set_application_status(conn, application_id=undated, to_status="rejected", source="user")
    with engine.connect() as conn:
        records = oc.load_records(conn)
    engine.dispose()
    assert [(r.application_id, r.undated_import) for r in records] == [
        (dated, False), (undated, True),
    ]
    report = outcomes_report(records, now)
    assert report["overall"]["responded"]["k"] == 2
    assert report["days_to_answer"]["median_days"] == pytest.approx(8.0)
    assert (report["days_to_answer"]["n"], report["days_to_answer"]["timing_unknown"]) == (1, 1)


def test_the_lead_time_segment_reads_the_entry_date_of_an_entry_correction(
    _scratch: None, tmp_path: Path
) -> None:
    """Entered `rejected` on day 1, corrected to `applied` on day 9, first seen on day 0: the
    "first seen to applied" segment reads "0-2 days" (from the entry date, day 1). Mutation
    watched failing: stamping the correction date (band "8-30 days")."""
    from sqlalchemy import insert

    from boardwatch.store.applications import create_application, set_application_status
    from boardwatch.store.db import ensure_schema, get_engine
    from boardwatch.store.tables import jobs

    # First seen on day 0. Entered as `rejected` on day 1 (band "0-2 days" from day 1);
    # corrected to `applied` on day 9, which at the correction date would read "8-30 days".
    day0 = datetime(2026, 10, 1, 12, 0)
    day1 = day0 + timedelta(days=1)
    day9 = day0 + timedelta(days=9)
    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    with engine.begin() as conn:
        job = int(conn.execute(insert(jobs).values(created_at=day0)).inserted_primary_key[0])
        app = create_application(
            conn, job_id=job, posting_version_id=None, status="rejected", source="user",
            occurred_at=day1, detail={"sent": {"first_seen": day0.isoformat()}},
        )
        set_application_status(conn, application_id=app, to_status="applied", source="user",
                               occurred_at=day9)
    with engine.connect() as conn:
        (record,) = oc.load_records(conn)
    engine.dispose()
    assert record.submitted_at == day1
    assert oc._lead_time(record.sent, record) == "0-2 days"
    report = outcomes_report([record], NOW)
    rows = {r["segment"]: r for r in report["segments"]["first seen to applied"]}
    assert rows["0-2 days"]["applications"] == 1
    assert "8-30 days" not in rows


def test_stats_outcomes_reads_without_writing_and_stats_alone_still_runs(
    _scratch: None, tmp_path: Path
) -> None:
    """The subcommand opens the store read-only. Mutation watched failing: opening it through
    `build_context` (an older store would be migrated; here the revision check refuses)."""
    import sqlite3

    from sqlalchemy import text
    from typer.testing import CliRunner

    from boardwatch.cli.app import app
    from boardwatch.store.db import ensure_schema, get_engine, schema_chain

    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": schema_chain()[1]})
    engine.dispose()
    runner = CliRunner()
    refused = runner.invoke(app, ["--data-dir", str(tmp_path / "data"), "stats", "outcomes"])
    assert refused.exit_code == 1
    db = sqlite3.connect(f"file:{tmp_path / 'data' / 'boardwatch.db'}?mode=ro", uri=True)
    try:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone()[0] == schema_chain()[1]
    finally:
        db.close()
    help_text = runner.invoke(app, ["stats", "--help"]).output
    assert "outcomes" in help_text and "--days" in help_text


def test_the_cli_separates_two_ranges_whole_percents_would_print_as_touching() -> None:
    """Lower bound 0.2046 vs upper bound 0.2040 do not overlap and must not both read 20%, as the
    web panel's test pins (group D checkpoint, item 11). Not 0.2045: Python rounds that float to
    20.4. Mutation watched failing: `:.0%`."""
    from boardwatch.cli.stats_cmd import _said

    top = {"k": 10, "n": 20, "rate": 0.5, "ci": [0.2046, 0.7]}
    bottom = {"k": 1, "n": 20, "rate": 0.05, "ci": [0.01, 0.204]}
    assert _said(bottom) == "5.0% [1.0%–20.4%]"
    assert _said(top) == "50.0% [20.5%–70.0%]"
