"""T340: what `scan/coordinator._sweep_facts` reads about an armed board's earlier scans.

Its guard and undrained-sweep facts come from `pipeline_scan` rows only, the rows T334's guarded
streak counts, so a standalone `boardwatch scan` cannot move a guarded board off full listings
(slice 2's Codex round 3). A head scan (slice 3) is never a full listing, whatever its status.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Engine, insert

from boardwatch.scan.coordinator import _sweep_facts
from boardwatch.store import tables
from boardwatch.store.queries import insert_run

AT = datetime(2026, 12, 1, 10, 0)
ARMED = frozenset({"smartrecruiters"})


def _company(engine: Engine) -> int:
    with engine.begin() as conn:
        return int(conn.execute(insert(tables.companies).values(
            name="Acme", provider="smartrecruiters", slug="acme", source="user", watched=True,
        )).inserted_primary_key[0])


def _scan(engine: Engine, company: int, status: str, *, pipeline: bool = True,
          guarded: bool = False, head: bool = False, window: datetime | None = None) -> None:
    run = insert_run(engine)
    with engine.begin() as conn:
        conn.execute(insert(tables.board_scans).values(
            run_id=run, company_id=company, started_at=AT, finished_at=AT, status=status,
            postings_listed=1, pipeline_scan=pipeline, empty_guarded=guarded, head_scan=head,
            released_after=window,
        ))


def _facts(engine: Engine) -> object:
    run = insert_run(engine)
    with engine.connect() as conn:
        return _sweep_facts(conn, ARMED, run, 7)


def test_a_standalone_scan_does_not_clear_the_guard_a_nightly_set(engine: Engine) -> None:
    company = _company(engine)
    _scan(engine, company, "complete", guarded=True)
    _scan(engine, company, "complete", pipeline=False)  # answered, outside the streak
    assert _facts(engine).guarded == {company}  # type: ignore[attr-defined]


def test_a_nightly_that_answered_clears_the_guard(engine: Engine) -> None:
    """The control: the same answer on a nightly breaks the streak, so the board leaves sweeps."""
    company = _company(engine)
    _scan(engine, company, "complete", guarded=True)
    _scan(engine, company, "complete")
    assert _facts(engine).guarded == frozenset()  # type: ignore[attr-defined]


def test_a_standalone_sweep_that_failed_is_not_an_undrained_sweep(engine: Engine) -> None:
    company = _company(engine)
    _scan(engine, company, "complete")
    _scan(engine, company, "failed", pipeline=False)
    facts = _facts(engine)
    assert (facts.sweep_undrained, facts.undrained_last) == (frozenset(), frozenset())  # type: ignore[attr-defined]


def test_a_nightly_sweep_that_failed_is_an_undrained_sweep(engine: Engine) -> None:
    company = _company(engine)
    _scan(engine, company, "complete")
    _scan(engine, company, "failed")
    facts = _facts(engine)
    assert (facts.sweep_undrained, facts.undrained_last) == ({company}, {company})  # type: ignore[attr-defined]


def test_a_head_scan_that_did_not_drain_is_no_full_listing(engine: Engine) -> None:
    """The newest full listing stays the `complete` one; the head is only the newest scan."""
    company = _company(engine)
    _scan(engine, company, "complete")
    _scan(engine, company, "partial", head=True)
    facts = _facts(engine)
    assert (facts.sweep_undrained, facts.undrained_last) == (frozenset(), frozenset())  # type: ignore[attr-defined]


def test_a_standalone_window_after_a_failed_nightly_sweep_is_the_night_between(
    engine: Engine,
) -> None:
    """Codex verification round: the failed nightly sweep stays undrained, but it is no longer the
    newest scan, so the next scan sweeps. Read from nightly rows alone, a board scanned only
    standalone from then on would list windows for good. The control is the nightly test above."""
    company = _company(engine)
    _scan(engine, company, "complete")
    _scan(engine, company, "failed")
    _scan(engine, company, "head", pipeline=False, window=AT)
    facts = _facts(engine)
    assert (facts.sweep_undrained, facts.undrained_last) == ({company}, frozenset())  # type: ignore[attr-defined]
