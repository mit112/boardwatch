"""T340: what `scan/coordinator._sweep_facts` reads about an armed board's earlier scans.

Its guard and undrained-sweep facts come from `pipeline_scan` rows only, the rows T334's guarded
streak counts, so a standalone `boardwatch scan` cannot move a guarded board off full listings
(slice 2's Codex round 3). A head scan (slice 3) is never a full listing, whatever its status, and
never stands in for one as the board's run count (D-715).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Engine, insert, update

from boardwatch.core.models import BoardSnapshot, RawPosting
from boardwatch.scan.apply import apply_board
from boardwatch.scan.coordinator import _sweep_facts
from boardwatch.store import tables
from boardwatch.store.queries import insert_run

AT = datetime(2026, 12, 1, 10, 0)
ARMED = frozenset({"smartrecruiters"})


def _company(engine: Engine, slug: str = "acme") -> int:
    with engine.begin() as conn:
        return int(conn.execute(insert(tables.companies).values(
            name=slug, provider="smartrecruiters", slug=slug, source="user", watched=True,
        )).inserted_primary_key[0])


def _scan(engine: Engine, company: int, status: str, *, pipeline: bool = True,
          guarded: bool = False, head: bool = False, pages: int | None = None,
          runs: int | None = None, window: datetime | None = None) -> None:
    run = insert_run(engine)
    with engine.begin() as conn:
        conn.execute(insert(tables.board_scans).values(
            run_id=run, company_id=company, started_at=AT, finished_at=AT, status=status,
            postings_listed=1, pipeline_scan=pipeline, empty_guarded=guarded, head_scan=head,
            listing_pages=pages, listing_runs=runs, released_after=window,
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


def test_the_run_count_is_the_latest_full_listing_that_enumerated(engine: Engine) -> None:
    """A `partial` full listing enumerated and counts; a head prefix and a listing that never
    started (no pages) do not replace it."""
    company = _company(engine)
    _scan(engine, company, "complete", pages=5, runs=1)
    _scan(engine, company, "partial", pages=5, runs=2)
    _scan(engine, company, "partial", head=True, pages=2)
    _scan(engine, company, "failed")
    assert _facts(engine).listing_runs == {company: 2}  # type: ignore[attr-defined]


def test_a_split_listing_states_no_run_count_and_is_not_skipped(engine: Engine) -> None:
    """The control for the test above: the newest full listing's NULL (a facet split, T351) is the
    answer, never the older count beneath it."""
    company = _company(engine)
    _scan(engine, company, "complete", pages=5, runs=1)
    _scan(engine, company, "complete", pages=12)
    assert _facts(engine).listing_runs == {company: None}  # type: ignore[attr-defined]


def test_holds_open_names_the_boards_with_an_open_posting(engine: Engine) -> None:
    holding, empty, closed = (_company(engine, slug) for slug in ("a", "b", "c"))
    for company in (holding, closed):
        posting = RawPosting(provider_posting_id="1", title="t", url="https://x/1", locations=[],
                             body_text="b", raw_json={})
        apply_board(engine, BoardSnapshot(status="partial", postings=[posting], url="u",
                                          listed_ids=frozenset({"1"}), error="x"),
                    company, insert_run(engine))  # not a nightly row: no fact reads it
    with engine.begin() as conn:
        conn.execute(update(tables.postings).where(tables.postings.c.company_id == closed)
                     .values(status="closed"))
    assert _facts(engine).holds_open == {holding}  # type: ignore[attr-defined]
    assert empty not in _facts(engine).holds_open  # type: ignore[attr-defined]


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


def test_the_runs_own_scans_are_not_its_facts(engine: Engine) -> None:
    """A continued run (T353) decides each board it has left exactly as the killed attempt would
    have: a guarded 100-page `complete` row the run itself already wrote is not an earlier scan,
    so neither the guard nor the stagger moves. One page each: nights 1 and 5 of 7 (midpoints
    0.5 and 1.5 of 2); with 100 pages for the first, 3 and 6."""
    first, second = _company(engine, "a"), _company(engine, "b")
    for company in (first, second):
        _scan(engine, company, "complete", pages=1)
    run = insert_run(engine)
    with engine.begin() as conn:
        conn.execute(insert(tables.board_scans).values(
            run_id=run, company_id=first, started_at=AT, finished_at=AT, status="complete",
            postings_listed=0, pipeline_scan=True, empty_guarded=True, listing_pages=100,
        ))
    with engine.connect() as conn:
        facts = _sweep_facts(conn, ARMED, run, 7)
    assert facts.guarded == frozenset()
    assert facts.slots == {first: 1, second: 5}
