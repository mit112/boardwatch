"""T398: `reports/outcomes.py`, whether the ranking predicts responses.

The ledgers are synthetic and built here, so every expected rate is counted by hand from the
fixture, never by re-running the report. Wilson bounds are checked against values computed by
hand from the formula (and, for 81/263, against Newcombe's 1998 published example). Each test
that defends a rule names the mutation it was watched failing against.
"""

from __future__ import annotations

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
    assert oc.fold(records[0], utcnow() + timedelta(days=1)).interviewed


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
