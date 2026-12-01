"""T340 slice 5: what the arming report reads from the store (`store/sweep_queries.py`).

Nightly rows only (`pipeline_scan` board rows of a run that is not incremental), per provider,
with each count a real count: `func.sum` over a boolean once read back as `True` (1) for any
count above zero, which only a provider with two or more matching boards shows.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Engine, insert, update

from boardwatch.store import tables
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queries import insert_run
from boardwatch.store.sweep_queries import (
    ProviderRun,
    first_scoped_run,
    nightly_runs,
    provider_runs,
)

PROVIDERS = ("oraclehcm", "smartrecruiters", "workday")
NIGHT_1 = datetime(2026, 11, 20, 10, 0)
NIGHT_2 = datetime(2026, 11, 21, 10, 0)


def _company(engine: Engine, provider: str, slug: str) -> int:
    with engine.begin() as conn:
        return int(conn.execute(insert(tables.companies).values(
            name=slug, provider=provider, slug=slug, source="user", watched=True,
        )).inserted_primary_key[0])


def _run(engine: Engine, at: datetime, *, incremental: bool = False, done: bool = True) -> int:
    run = insert_run(engine, incremental=incremental)
    with engine.begin() as conn:
        conn.execute(update(tables.runs).where(tables.runs.c.id == run).values(
            started_at=at, finished_at=at if done else None,
        ))
    return run


def _scan(engine: Engine, run: int, company: int, status: str = "complete", *,
          pipeline: bool = True, head: bool = False, window: datetime | None = None,
          pages: int | None = None, requests: int | None = None, seconds: float | None = None,
          kind: str = "board") -> None:
    with engine.begin() as conn:
        conn.execute(insert(tables.board_scans).values(
            run_id=run, company_id=company, started_at=NIGHT_1, finished_at=NIGHT_1,
            status=status, postings_listed=0, pipeline_scan=pipeline, head_scan=head,
            released_after=window, listing_pages=pages, fetch_requests=requests,
            request_seconds=seconds, scan_kind=kind,
        ))


def _events(engine: Engine, run: int, company: int, kind: str, n: int) -> None:
    with engine.begin() as conn:
        for i in range(n):
            job = int(conn.execute(insert(tables.jobs).values(created_at=NIGHT_1))
                      .inserted_primary_key[0])
            posting = insert_posting(
                conn, company_id=company, job_id=job, provider_posting_id=f"{run}-{kind}-{i}",
                title="t", normalized_title="t", remote_policy="unknown", first_seen_at=NIGHT_1,
                last_seen_at=NIGHT_1, status="open", consecutive_missing=0,
                content_hash=f"h-{company}-{run}-{kind}-{i}", body_text="b",
            )
            conn.execute(insert(tables.posting_events).values(
                posting_id=posting, kind=kind, run_id=run, created_at=NIGHT_1,
            ))


def _fleet(engine: Engine) -> dict[str, int]:
    """Night 1 lists everything in full; a standalone run then reads a Workday head; night 2 reads
    two Workday heads and a SmartRecruiters window; an incremental run reads more."""
    ids = {slug: _company(engine, provider, slug) for provider, slug in (
        ("workday", "wd1"), ("workday", "wd2"), ("workday", "wd3"),
        ("smartrecruiters", "sr1"), ("greenhouse", "gh1"), ("workday", "wd9"),
    )}
    night_1 = _run(engine, NIGHT_1)
    _scan(engine, night_1, ids["wd1"], pages=10, requests=12, seconds=1.5)
    _scan(engine, night_1, ids["wd2"], "failed", requests=3, seconds=0.5)
    _scan(engine, night_1, ids["wd3"], pages=5)
    _scan(engine, night_1, ids["wd1"], kind="lane")  # a lane touching the board: not a board scan
    _scan(engine, night_1, ids["sr1"])
    _scan(engine, night_1, ids["gh1"])
    _events(engine, night_1, ids["wd1"], "new", 2)
    _events(engine, night_1, ids["wd3"], "closed", 1)
    _events(engine, night_1, ids["wd1"], "revised", 1)
    _events(engine, night_1, ids["gh1"], "closed", 4)
    # A death-probe closure on a board the nightly never scanned: not a closure on a swept board.
    _events(engine, night_1, ids["wd9"], "closed", 5)
    standalone = _run(engine, NIGHT_1)
    _scan(engine, standalone, ids["wd1"], "head", pipeline=False, head=True)
    night_2 = _run(engine, NIGHT_2)
    _scan(engine, night_2, ids["wd1"], "head", head=True)
    _scan(engine, night_2, ids["wd2"], "partial", head=True)
    _scan(engine, night_2, ids["wd3"])
    _scan(engine, night_2, ids["sr1"], "head", window=NIGHT_1)
    _events(engine, night_2, ids["sr1"], "closed", 2)
    _events(engine, night_2, ids["wd3"], "reopened", 3)  # wd3 listed in full that night
    _events(engine, night_2, ids["wd1"], "reopened", 1)  # wd1 read by its head
    incremental = _run(engine, NIGHT_2, incremental=True)
    _scan(engine, incremental, ids["wd1"])
    return {**ids, "night_1": night_1, "standalone": standalone, "night_2": night_2}


def test_each_nightly_run_is_counted_per_provider(engine: Engine) -> None:
    ids = _fleet(engine)
    with engine.connect() as conn:
        rows = provider_runs(conn, PROVIDERS, datetime(2026, 11, 1))
    assert rows == [
        ProviderRun(ids["night_1"], NIGHT_1, "smartrecruiters", boards=1, full=1, window=0,
                    head=0, failed=0, listing_pages=None, fetch_requests=None,
                    request_seconds=None, new=0, closed=0, reopened=0, reopened_full=0),
        ProviderRun(ids["night_1"], NIGHT_1, "workday", boards=3, full=3, window=0, head=0,
                    failed=1, listing_pages=15, fetch_requests=15, request_seconds=2.0, new=2,
                    closed=1, reopened=0, reopened_full=0),
        ProviderRun(ids["night_2"], NIGHT_2, "smartrecruiters", boards=1, full=0, window=1,
                    head=0, failed=0, listing_pages=None, fetch_requests=None,
                    request_seconds=None, new=0, closed=2, reopened=0, reopened_full=0),
        ProviderRun(ids["night_2"], NIGHT_2, "workday", boards=3, full=1, window=0, head=2,
                    failed=0, listing_pages=None, fetch_requests=None, request_seconds=None,
                    new=0, closed=0, reopened=4, reopened_full=3),
    ]


def test_runs_before_since_are_not_read(engine: Engine) -> None:
    ids = _fleet(engine)
    with engine.connect() as conn:
        rows = provider_runs(conn, PROVIDERS, NIGHT_2)
    assert {r.run_id for r in rows} == {ids["night_2"]}


def test_the_armed_night_is_the_first_nightly_window_or_head(engine: Engine) -> None:
    """The standalone head before night 2 is not the night it was armed; Oracle never was."""
    ids = _fleet(engine)
    with engine.connect() as conn:
        armed = first_scoped_run(conn, PROVIDERS)
    assert armed == {
        "smartrecruiters": ids["night_2"], "workday": ids["night_2"],
    }


def test_an_incremental_runs_head_is_not_the_armed_night(engine: Engine) -> None:
    """Codex round 1: a scoped incremental run is not a nightly, so it cannot date the arming."""
    wd = _company(engine, "workday", "wd1")
    early = _run(engine, NIGHT_1, incremental=True)
    _scan(engine, early, wd, "head", head=True)
    night = _run(engine, NIGHT_2)
    _scan(engine, night, wd, "head", head=True)
    with engine.connect() as conn:
        assert first_scoped_run(conn, PROVIDERS) == {"workday": night}


def test_a_nightly_still_running_is_not_read(engine: Engine) -> None:
    """Codex verification round: its boards saved so far would make its night read low, and the
    week's verdict move once it finished."""
    ids = _fleet(engine)
    running = _run(engine, datetime(2026, 11, 22, 10, 0), done=False)
    _scan(engine, running, ids["wd1"])
    with engine.connect() as conn:
        rows = provider_runs(conn, PROVIDERS, datetime(2026, 11, 1))
    assert {r.run_id for r in rows} == {ids["night_1"], ids["night_2"]}


def test_nightly_runs_include_a_night_with_no_head_scan_provider(engine: Engine) -> None:
    """Codex verification round: the fleet and the week anchor are every finished nightly,
    whatever it scanned; a standalone-only run, an incremental one and one still running are not."""
    ids = _fleet(engine)
    greenhouse_only = _run(engine, datetime(2026, 11, 22, 10, 0))
    _scan(engine, greenhouse_only, ids["gh1"])
    running = _run(engine, datetime(2026, 11, 23, 10, 0), done=False)
    _scan(engine, running, ids["gh1"])
    with engine.connect() as conn:
        found = [run for run, _ in nightly_runs(conn, datetime(2026, 11, 1))]
    assert found == [ids["night_1"], ids["night_2"], greenhouse_only]
