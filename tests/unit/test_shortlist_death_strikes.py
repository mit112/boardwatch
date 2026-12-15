"""D-665: the shortlist probe's answers count toward the sweep's two-strike close.

What is under test is that it inherits every narrowing of D-325, because each is a way a daily
probe of the highest-ranked postings could quietly start closing live jobs.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path

import pytest
from sqlalchemy import Engine, insert, select, update

from boardwatch.core.clock import utcnow
from boardwatch.core.liveness import Liveness, verdict_for_eightfold_legacy_job
from boardwatch.pipeline.death_probe import (
    CLOSING_SIGNALS,
    GUARD_DRAIN_NIGHTS,
    LISTING_ENDPOINTS,
    strike_from_shortlist,
)
from boardwatch.store import tables
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queries import insert_run

TTL = 24
_serial = count()


def _dead(pid: int, signal: str = "refetch_gone") -> Liveness:
    return Liveness(posting_id=pid, verdict="dead", signal=signal, detail="gone")


def _alive(pid: int) -> Liveness:
    return Liveness(posting_id=pid, verdict="alive", signal="refetch_ok", detail="HTTP 200")


def _unknown(pid: int, signal: str = "refetch_error") -> Liveness:
    return Liveness(posting_id=pid, verdict="unknown", signal=signal, detail="timeout")


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    built = get_engine(tmp_path / "data")
    ensure_schema(built)
    return built


def _posting(
    engine: Engine,
    *,
    provider: str = "linkedin",
    watched: bool = False,
    status: str = "open",
    strikes: int = 0,
    probed_hours_ago: float | None = None,
) -> int:
    now = utcnow()
    serial = next(_serial)
    with engine.begin() as conn:
        company = conn.execute(
            insert(tables.companies).values(
                name="Acme",
                provider=provider,
                slug=f"acme-{serial}",
                source="lane",
                watched=watched,
            )
        ).inserted_primary_key[0]
        job = conn.execute(insert(tables.jobs).values(created_at=now)).inserted_primary_key[0]
        return int(
            insert_posting(conn,
                    company_id=company,
                    job_id=job,
                    provider_posting_id=f"p-{serial}",
                    title="Backend Engineer",
                    normalized_title="backend engineer",
                    url="https://example.test/j/1",
                    locations_json=["Remote"],
                    remote_policy="remote",
                    first_seen_at=now,
                    last_seen_at=now,
                    status=status,
                    consecutive_missing=0,
                    death_strikes=strikes,
                    last_death_probe_at=(
                        None
                        if probed_hours_ago is None
                        else now - timedelta(hours=probed_hours_ago)
                    ),
                    content_hash="h",
                    body_text="body",
                )
        )


def _row(engine: Engine, pid: int) -> tuple[str, int, datetime | None]:
    with engine.connect() as conn:
        row = conn.execute(
            select(
                tables.postings.c.status,
                tables.postings.c.death_strikes,
                tables.postings.c.last_death_probe_at,
            ).where(tables.postings.c.id == pid)
        ).one()
    return str(row.status), int(row.death_strikes), row.last_death_probe_at


def _closed_events(engine: Engine, pid: int) -> int:
    with engine.connect() as conn:
        return len(
            conn.execute(
                select(tables.posting_events.c.id).where(
                    tables.posting_events.c.posting_id == pid,
                    tables.posting_events.c.kind == "closed",
                )
            ).all()
        )


def _strike(engine: Engine, *results: Liveness) -> tuple[int, int, int]:
    report = strike_from_shortlist(
        engine,
        {r.posting_id: r for r in results},
        run_id=insert_run(engine),
        ttl_hours=TTL,
    )
    return report.struck, report.closed, report.cleared


@pytest.mark.parametrize("signal", sorted(CLOSING_SIGNALS))
def test_each_closing_signal_strikes_and_one_strike_does_not_close(
    engine: Engine, signal: str
) -> None:
    pid = _posting(engine)
    assert _strike(engine, _dead(pid, signal)) == (1, 0, 0)
    status, strikes, stamped = _row(engine, pid)
    assert (status, strikes) == ("open", 1)
    assert stamped is not None
    assert _closed_events(engine, pid) == 0


def test_a_second_strike_a_ttl_later_closes_and_writes_the_event(engine: Engine) -> None:
    pid = _posting(engine, strikes=1, probed_hours_ago=TTL + 1)
    assert _strike(engine, _dead(pid)) == (1, 1, 0)
    assert _row(engine, pid)[:2] == ("closed", 2)
    assert _closed_events(engine, pid) == 1


def test_a_second_strike_inside_the_ttl_is_refused(engine: Engine) -> None:
    """The guard against the sweep and the shortlist closing one row inside a single run."""
    pid = _posting(engine, strikes=1, probed_hours_ago=TTL - 1)
    before = _row(engine, pid)
    assert _strike(engine, _dead(pid)) == (0, 0, 0)
    assert _row(engine, pid) == before


def test_a_short_ttl_cannot_close_a_row_inside_one_slow_run(engine: Engine) -> None:
    """The run began 3 h ago and the sweep struck this row 2 h ago. A 1 h TTL has elapsed; the
    second strike must still wait for another run."""
    pid = _posting(engine, strikes=1, probed_hours_ago=2)
    run_id = insert_run(engine)
    with engine.begin() as conn:
        conn.execute(
            update(tables.runs)
            .where(tables.runs.c.id == run_id)
            .values(started_at=utcnow() - timedelta(hours=3))
        )
    report = strike_from_shortlist(engine, {pid: _dead(pid)}, run_id=run_id, ttl_hours=1)
    assert (report.struck, report.closed) == (0, 0)
    assert _row(engine, pid)[:2] == ("open", 1)


def test_a_short_ttl_still_strikes_a_row_stamped_by_an_earlier_run(engine: Engine) -> None:
    pid = _posting(engine, strikes=1, probed_hours_ago=2)
    report = strike_from_shortlist(
        engine, {pid: _dead(pid)}, run_id=insert_run(engine), ttl_hours=1
    )
    assert (report.struck, report.closed) == (1, 1)


@pytest.mark.parametrize("signal", ["refetch_error", "refetch_gone_after_redirect"])
def test_an_unknown_answer_changes_nothing(engine: Engine, signal: str) -> None:
    pid = _posting(engine, strikes=1, probed_hours_ago=TTL + 1)
    before = _row(engine, pid)
    assert _strike(engine, _unknown(pid, signal)) == (0, 0, 0)
    assert _row(engine, pid) == before


@pytest.mark.parametrize("hours", [TTL - 1, TTL + 1])
def test_an_alive_answer_clears_on_both_sides_of_the_ttl(engine: Engine, hours: int) -> None:
    pid = _posting(engine, strikes=1, probed_hours_ago=hours)
    assert _strike(engine, _alive(pid)) == (0, 0, 1)
    assert _row(engine, pid)[:2] == ("open", 0)


def test_an_alive_answer_inside_the_ttl_does_not_slide_the_stamp(engine: Engine) -> None:
    pid = _posting(engine, strikes=1, probed_hours_ago=TTL - 1)
    before = _row(engine, pid)[2]
    _strike(engine, _alive(pid))
    assert _row(engine, pid)[2] == before


def test_a_legacy_eightfold_200_with_its_own_id_does_not_clear_a_strike(engine: Engine) -> None:
    """T346: a legacy Eightfold tenant answers 200 with a closed job's own record (17 of 17
    scanner-closed, 2026-12-14), so that answer is `unknown` and the strike it meets survives —
    on the shortlist path, as on the sweep's."""
    pid = _posting(engine, provider="eightfold", strikes=1, probed_hours_ago=TTL + 1)
    before = _row(engine, pid)
    body = json.dumps({"id": 790318081427, "name": "Engineer"}).encode()
    result = verdict_for_eightfold_legacy_job(pid, 200, body, position_id="790318081427")
    assert (result.verdict, result.signal) == ("unknown", "refetch_error")
    assert _strike(engine, result) == (0, 0, 0)
    assert _row(engine, pid) == before


def test_an_alive_answer_past_the_ttl_spends_the_sweeps_turn(engine: Engine) -> None:
    pid = _posting(engine, probed_hours_ago=TTL + 1)
    before = _row(engine, pid)[2]
    assert before is not None
    _strike(engine, _alive(pid))
    after = _row(engine, pid)[2]
    assert after is not None and after > before


def test_a_watched_board_keeps_its_own_closing_path(engine: Engine) -> None:
    dead = _posting(engine, provider="ashby", watched=True, strikes=1, probed_hours_ago=TTL + 1)
    alive = _posting(engine, provider="jobapps", watched=True, strikes=1)
    assert _strike(engine, _dead(dead), _alive(alive)) == (0, 0, 0)
    assert _row(engine, dead)[:2] == ("open", 1)
    assert _row(engine, alive)[:2] == ("open", 1)


_PARTIAL = {"status": "partial"}
_FAILED = {"status": "failed", "dead": True}
_GUARDED = {"status": "complete", "empty_guarded": True}
_COMPLETE = {"status": "complete", "empty_guarded": False}
_UNCHANGED = {"status": "unchanged"}


def _nights(engine: Engine, pid: int, scans: list[dict[str, object]], **extra: object) -> None:
    """One pipeline scan of the posting's board a day, oldest first, the last one today."""
    with engine.begin() as conn:
        board = conn.execute(
            select(tables.postings.c.company_id).where(tables.postings.c.id == pid)
        ).scalar_one()
    for ago, scan in zip(range(len(scans) - 1, -1, -1), scans, strict=True):
        at = utcnow() - timedelta(days=ago)
        run_id = insert_run(engine)
        with engine.begin() as conn:
            conn.execute(insert(tables.board_scans).values(
                {"run_id": run_id, "company_id": board, "started_at": at, "finished_at": at,
                 "scan_kind": "board", "pipeline_scan": True, **scan, **extra}
            ))


@pytest.mark.parametrize("provider", ["ashby", "greenhouse", "lever", "oraclehcm", "workday"])
@pytest.mark.parametrize("night", [_PARTIAL, _FAILED, _GUARDED], ids=["partial", "404", "guarded"])
def test_a_watched_board_that_never_vouches_is_closed_by_the_answer(
    engine: Engine, night: dict[str, object], provider: str
) -> None:
    """T419: the same dead postings were withheld every night and nothing could close them."""
    pid = _posting(engine, provider=provider, watched=True)
    _nights(engine, pid, [_COMPLETE] + [night] * GUARD_DRAIN_NIGHTS)
    assert _strike(engine, _dead(pid)) == (1, 0, 0)
    assert _row(engine, pid)[:2] == ("open", 1)
    with engine.begin() as conn:
        conn.execute(update(tables.postings).values(
            last_death_probe_at=utcnow() - timedelta(hours=TTL + 1)
        ))
    assert _strike(engine, _dead(pid)) == (1, 1, 0)
    assert _row(engine, pid)[0] == "closed"
    assert _closed_events(engine, pid) == 1


@pytest.mark.parametrize(
    "scans",
    [
        [_PARTIAL] * (GUARD_DRAIN_NIGHTS - 1),
        [_PARTIAL] * GUARD_DRAIN_NIGHTS + [_COMPLETE],
        [_PARTIAL] * GUARD_DRAIN_NIGHTS + [_UNCHANGED],
        [_PARTIAL] * GUARD_DRAIN_NIGHTS + [_COMPLETE] + [_PARTIAL] * (GUARD_DRAIN_NIGHTS - 1),
    ],
    ids=["too few nights", "complete tonight", "unchanged tonight", "vouched 13 nights ago"],
)
def test_a_board_that_vouched_lately_keeps_its_own_closing_path(
    engine: Engine, scans: list[dict[str, object]]
) -> None:
    pid = _posting(engine, watched=True, strikes=1, probed_hours_ago=TTL + 1)
    _nights(engine, pid, scans)
    assert _strike(engine, _dead(pid)) == (0, 0, 0)
    assert _row(engine, pid)[:2] == ("open", 1)


@pytest.mark.parametrize("extra", [{"pipeline_scan": False}, {"scan_kind": "lane"}])
def test_only_the_pipelines_own_board_scans_make_a_streak(
    engine: Engine, extra: dict[str, object]
) -> None:
    pid = _posting(engine, watched=True, strikes=1, probed_hours_ago=TTL + 1)
    _nights(engine, pid, [_PARTIAL] * GUARD_DRAIN_NIGHTS, **extra)
    assert _strike(engine, _dead(pid)) == (0, 0, 0)


def test_many_scans_in_one_day_are_one_night(engine: Engine) -> None:
    pid = _posting(engine, watched=True, strikes=1, probed_hours_ago=TTL + 1)
    _nights(engine, pid, [_PARTIAL] * GUARD_DRAIN_NIGHTS, started_at=utcnow())
    assert _strike(engine, _dead(pid)) == (0, 0, 0)


@pytest.mark.parametrize("provider", sorted(LISTING_ENDPOINTS))
def test_a_listing_path_row_is_never_touched_by_its_url(engine: Engine, provider: str) -> None:
    """T89: a dead Ashby row's URL answers 200, which must not clear the strike its listing earned."""
    struck = _posting(engine, provider=provider, strikes=1, probed_hours_ago=TTL + 1)
    dead = _posting(engine, provider=provider, strikes=1, probed_hours_ago=TTL + 1)
    assert _strike(engine, _alive(struck), _dead(dead)) == (0, 0, 0)
    assert _row(engine, struck)[:2] == ("open", 1)
    assert _row(engine, dead)[:2] == ("open", 1)


def test_a_row_already_closed_is_left_alone(engine: Engine) -> None:
    pid = _posting(engine, status="closed", strikes=2, probed_hours_ago=TTL + 1)
    assert _strike(engine, _dead(pid)) == (0, 0, 0)
    assert _strike(engine, _alive(pid)) == (0, 0, 0)
    assert _row(engine, pid)[:2] == ("closed", 2)
    assert _closed_events(engine, pid) == 0


def test_only_the_named_postings_change(engine: Engine) -> None:
    named = _posting(engine)
    other = _posting(engine, strikes=1, probed_hours_ago=TTL + 1)
    _strike(engine, _dead(named))
    assert _row(engine, other)[:2] == ("open", 1)
