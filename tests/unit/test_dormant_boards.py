"""T452: an old job on a board that stopped posting is held, and an old job alone never is.

The boards are the shapes measured in the live store on 2026-12-21: Jobsbridge (1,631 jobs, newest
2017), Palantir (one job from 2014 on a board with 187 from the last year), Battelle (new jobs every
week, each stamped 2018) and an aggregator lane that has seen six jobs of one employer.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Connection, Engine, func, insert, select

from boardwatch.cli.top_cmd import RankedResults, rank_open_postings
from boardwatch.core.clock import utcnow
from boardwatch.core.posting_identity import compute_identities
from boardwatch.core.settings import Settings
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.delivery_queries import delivered_unapplied, lane_decision, queue_detail
from boardwatch.store.dormant_boards import dormant_board_posting_ids
from boardwatch.store.identity_queries import load_identity_inputs, write_identities
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queries import save_profile
from boardwatch.store.tables import (
    artifacts,
    board_scans,
    companies,
    jobs,
    posting_versions,
    postings,
    runs,
)
from tests.conftest import write_bundled_role_taxonomy

NOW = utcnow()
YEARS_AGO = 3000


@pytest.fixture()
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "data"
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(root))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(root))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    write_bundled_role_taxonomy(root)
    return root


@pytest.fixture()
def engine(data_dir: Path) -> Engine:
    eng = get_engine(data_dir)
    ensure_schema(eng)
    with eng.begin() as conn:
        save_profile(
            conn, text="Backend engineer.", target_titles=["software engineer"], exclude_titles=[],
            locations=[], remote_only=False, skills=["python"], taxonomy_version="t",
            resume_max_pages=1,
        )
    return eng


@pytest.fixture(autouse=True)
def _every_lead_is_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    """A current `eligible` for every lead, so the apply lane is where each would otherwise be."""
    from boardwatch.store import delivery_queries

    monkeypatch.setattr(
        delivery_queries, "current_verdicts",
        lambda conn, version_ids, *_: {
            int(row.posting_id): "eligible"
            for row in conn.execute(
                select(posting_versions.c.posting_id).where(posting_versions.c.id.in_(version_ids))
            )
        },
    )


def _ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def _post(
    conn: Connection, company: str, *, posted: float | None, changed: float | None = None,
    seen: float = 80, status: str = "open", watched: bool = True, scanned: bool = True,
    twin_of: int | None = None, delivered: bool = True,
) -> int:
    """One job; `posted`, `changed` and `seen` are ages in days. A new board's first complete scan
    is the day its first job is seen. `twin_of` copies the title and text of an earlier job, by its
    place in the store."""
    n = int(conn.execute(select(func.count()).select_from(postings)).scalar_one())
    company_id = conn.execute(
        select(companies.c.id).where(companies.c.name == company)
    ).scalar_one_or_none() or int(conn.execute(insert(companies).values(
        name=company, provider="greenhouse", slug=company.lower(),
        source="user" if watched else "lane", watched=watched,
    )).inserted_primary_key[0])
    if scanned and conn.execute(
        select(func.count()).select_from(board_scans).where(board_scans.c.company_id == company_id)
    ).scalar_one() == 0:
        _scan(conn, company, age=seen)
    job_id = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
    t = n if twin_of is None else twin_of
    text = f"You will build services in Python. Python is required. Team {t}."
    posting_id = int(insert_posting(
        conn, company_id=company_id, job_id=job_id, provider_posting_id=f"p{n}",
        title=f"Software Engineer, Team {t}", normalized_title=f"software engineer team {t}",
        url=f"https://boards.test/{n}", locations_json=["Boston, MA"], remote_policy="onsite",
        posted_at=None if posted is None else _ago(posted),
        updated_at=None if changed is None else _ago(changed),
        first_seen_at=_ago(seen), last_seen_at=NOW, status=status, consecutive_missing=0,
        content_hash=f"h{t}", body_text=text,
    ))
    version_id = conn.execute(insert(posting_versions).values(
        posting_id=posting_id, content_hash=f"h{t}", body_text=text, captured_at=NOW,
        capture_reason="new",
    )).inserted_primary_key[0]
    if not delivered:
        return posting_id
    conn.execute(insert(artifacts).values(
        posting_version_id=version_id, kind="resume_tailored", uri=f"/out/{posting_id}.typ",
        generator="boardwatch.tailor", media_type="text/x-typst", meta_json={},
        created_at=NOW, run_id=None,
    ))
    return posting_id


def _scan(
    conn: Connection, company: str, *, age: float = 80, gated: int | None = 0,
    status: str = "complete", empty_guarded: bool = False,
) -> None:
    run_id = conn.execute(
        insert(runs).values(started_at=_ago(age), boards_attempted=1)
    ).inserted_primary_key[0]
    conn.execute(insert(board_scans).values(
        run_id=run_id, started_at=_ago(age), finished_at=_ago(age), status=status,
        company_id=conn.execute(select(companies.c.id).where(companies.c.name == company))
        .scalar_one(), postings_listed=1, listing_gated=gated, scan_kind="board",
        empty_guarded=empty_guarded,
    ))


def _dormant(conn: Connection, *, days: int = 730) -> set[int]:
    everything = [int(i) for i in conn.execute(select(postings.c.id)).scalars()]
    return dormant_board_posting_ids(conn, everything, days=days, now=NOW)


def test_every_old_job_on_a_board_that_stopped_posting_is_held(engine: Engine) -> None:
    with engine.begin() as conn:
        held = {_post(conn, "Jobsbridge", posted=YEARS_AGO + n) for n in range(3)}
        assert _dormant(conn) == held


@pytest.mark.parametrize("status", ["open", "closed"])
def test_an_old_job_on_a_board_that_still_posts_is_never_held(engine: Engine, status: str) -> None:
    """A closed recent job counts: the employer posted it, and filled it."""
    with engine.begin() as conn:
        _post(conn, "Palantir", posted=4700)
        _post(conn, "Palantir", posted=100, status=status)
        assert _dormant(conn) == set()


def test_a_job_with_no_date_is_never_held_and_does_not_keep_its_board_awake(engine: Engine) -> None:
    with engine.begin() as conn:
        old = _post(conn, "Marlabs", posted=YEARS_AGO)
        _post(conn, "Marlabs", posted=None)
        _post(conn, "Undated", posted=None)
        assert _dormant(conn) == {old}


def test_the_limit_is_the_boards_newest_date_and_the_setting_moves_it(engine: Engine) -> None:
    with engine.begin() as conn:
        _post(conn, "Inside", posted=730)
        _post(conn, "Inside", posted=731)
        past = _post(conn, "Past", posted=731)
        assert _dormant(conn) == {past}
        assert _dormant(conn, days=731) == set()


def test_a_job_the_employer_changed_lately_shows_the_board_is_in_use(engine: Engine) -> None:
    with engine.begin() as conn:
        _post(conn, "Etched", posted=800, changed=200)
        stale = _post(conn, "Untouched", posted=900, changed=800)
        assert _dormant(conn) == {stale}


def test_a_board_that_stamps_old_dates_on_new_jobs_is_not_dormant(engine: Engine) -> None:
    with engine.begin() as conn:
        _post(conn, "Battelle", posted=YEARS_AGO, seen=105)
        _post(conn, "Battelle", posted=YEARS_AGO, seen=3)
        _scan(conn, "Battelle", age=0)
        assert _dormant(conn) == set()


def test_the_first_read_of_a_board_is_not_a_new_job_and_neither_is_a_long_past_one(
    engine: Engine,
) -> None:
    """A board read for the first time last week, over several nights; and one whose late job came
    long ago, as when a profile change let the listing gate store jobs it had passed over."""
    with engine.begin() as conn:
        held = {
            _post(conn, "Fresh", posted=YEARS_AGO, seen=20),
            _post(conn, "Fresh", posted=YEARS_AGO, seen=5),
            _post(conn, "Regated", posted=YEARS_AGO, seen=200),
            _post(conn, "Regated", posted=YEARS_AGO, seen=70),
        }
        assert _dormant(conn) == held


def test_what_an_aggregator_lane_found_of_an_employer_is_not_its_board(engine: Engine) -> None:
    with engine.begin() as conn:
        _post(conn, "Smartz", posted=1300, watched=False)
        assert _dormant(conn) == set()


def test_a_board_that_gains_its_first_job_long_after_the_first_scan_is_not_dormant(
    engine: Engine,
) -> None:
    """The board was empty when it was first read, so the first job stored is not the first read."""
    with engine.begin() as conn:
        _post(conn, "Empty", posted=YEARS_AGO, seen=1, scanned=False)
        _scan(conn, "Empty", age=100)
        assert _dormant(conn) == set()


def test_a_board_whose_listing_was_not_stored_whole_is_never_dormant(engine: Engine) -> None:
    """The listing gate passes over jobs outside the user's field or country, so what the store
    holds is not what the board posts. Only the LAST complete scan says so."""
    with engine.begin() as conn:
        _post(conn, "Gated", posted=YEARS_AGO)
        _scan(conn, "Gated", age=1, gated=3)
        _post(conn, "Unknown", posted=YEARS_AGO)
        _scan(conn, "Unknown", age=1, gated=None)
        _post(conn, "Never", posted=YEARS_AGO, scanned=False)
        _scan(conn, "Never", age=1, status="partial")
        released = _post(conn, "Released", posted=YEARS_AGO, scanned=False)
        _scan(conn, "Released", age=80, gated=3)
        _scan(conn, "Released", age=1)
        _scan(conn, "Released", age=0, gated=None, status="unchanged")
        assert _dormant(conn) == {released}


def test_an_empty_answer_the_scan_did_not_believe_is_not_a_whole_read(engine: Engine) -> None:
    """It is recorded as complete with nothing passed over, because it listed nothing."""
    with engine.begin() as conn:
        _post(conn, "Busy", posted=YEARS_AGO, scanned=False)
        _scan(conn, "Busy", age=80, gated=3)
        _scan(conn, "Busy", age=1, empty_guarded=True)
        old = _post(conn, "Quiet", posted=YEARS_AGO)
        _scan(conn, "Quiet", age=1, gated=None, empty_guarded=True)
        assert _dormant(conn) == {old}


@pytest.mark.parametrize("status", ["head", "partial"])
def test_a_job_passed_over_since_the_last_complete_scan_shows_the_board_is_in_use(
    engine: Engine, status: str
) -> None:
    """Between two full listings a board can be read only for what is new."""
    with engine.begin() as conn:
        _post(conn, "Hiring", posted=YEARS_AGO)
        _scan(conn, "Hiring", age=1, gated=1, status=status)
        old = _post(conn, "Quiet", posted=YEARS_AGO)
        _scan(conn, "Quiet", age=1, status=status)
        assert _dormant(conn) == {old}


# ---------------------------------------------------------------------------------- the queue


def test_the_list_and_the_pane_hold_it_and_it_returns_when_the_board_posts(engine: Engine) -> None:
    with engine.begin() as conn:
        old = _post(conn, "Jobsbridge", posted=YEARS_AGO)
        fine = _post(conn, "Acme", posted=5)

    def reasons() -> dict[int, str | None]:
        with engine.connect() as conn:
            listed = {r.posting_id: lane_decision(r).reason
                      for r in delivered_unapplied(conn, skipped=set())}
            for posting_id, reason in listed.items():
                detail = queue_detail(conn, posting_id)
                assert detail is not None and lane_decision(detail.row).reason == reason
            return listed

    assert reasons() == {old: "dormant_board", fine: None}
    with engine.begin() as conn:
        new = _post(conn, "Jobsbridge", posted=1)
    assert reasons() == {old: None, fine: None, new: None}


def test_the_queue_reads_the_age_from_the_users_config(engine: Engine, data_dir: Path) -> None:
    with engine.begin() as conn:
        old = _post(conn, "Jobsbridge", posted=YEARS_AGO)
    (data_dir / "config.toml").write_text("dormant_board_days = 4000\n", encoding="utf-8")
    with engine.connect() as conn:
        (row,) = delivered_unapplied(conn, skipped=set())
        detail = queue_detail(conn, old)
    assert lane_decision(row).reason is None
    assert detail is not None and lane_decision(detail.row).reason is None


# ---------------------------------------------------------------------------------- the ranker


def _rank(engine: Engine, data_dir: Path, *, limit: int = 10, days: int = 730) -> RankedResults:
    settings = Settings(data_dir=data_dir, config_dir=data_dir, dormant_board_days=days)
    return rank_open_postings(engine, settings, limit=limit)


def test_a_held_job_takes_no_slate_place_and_is_counted_once(
    engine: Engine, data_dir: Path
) -> None:
    """Three held jobs and one place: counted as held, never as below the cutoff, whatever they
    score, and the place goes to the job on the live board. Each call marks what it shows `seen`,
    and a held job is never marked, so raising the age shows all three."""
    held: list[int] = []
    with engine.begin() as conn:
        for _ in range(3):
            held.append(_post(conn, "Jobsbridge", posted=YEARS_AGO))
        live = _post(conn, "Acme", posted=YEARS_AGO + 1)
        behind = _post(conn, "Acme", posted=5)
    results = _rank(engine, data_dir, limit=1)
    assert [p.posting_id for p in results.visible] == [behind]
    assert (results.hidden_dormant_board, results.hidden_below_cutoff) == (3, 1)
    assert results.considered == 5
    assert len(results.surfaced_job_ids) == 1
    assert [p.posting_id for p in _rank(engine, data_dir).visible] == [live]
    assert {p.posting_id for p in _rank(engine, data_dir, days=4000).visible} == set(held)


def _backfill_identities(engine: Engine) -> None:
    with engine.begin() as conn:
        for row in load_identity_inputs(conn):
            write_identities(conn, row.posting_id, compute_identities(row), now=NOW)


def test_a_held_job_does_not_hide_an_undated_copy_of_itself(
    engine: Engine, data_dir: Path
) -> None:
    """The held job was seen first, so it would be the one kept of the two."""
    with engine.begin() as conn:
        _post(conn, "Marlabs", posted=YEARS_AGO, seen=80, delivered=False)
        copy = _post(conn, "Marlabs", posted=None, seen=70, twin_of=0, delivered=False)
    _backfill_identities(engine)
    results = _rank(engine, data_dir)
    assert [p.posting_id for p in results.visible] == [copy]
    assert (results.hidden_dormant_board, results.hidden_duplicate) == (1, 0)
    with engine.begin() as conn:
        _post(conn, "Marlabs", posted=10, seen=60)
    _backfill_identities(engine)
    # The board is in use again, so nothing is held and the two are one job, kept once.
    again = _rank(engine, data_dir)
    assert (again.hidden_dormant_board, again.hidden_duplicate) == (0, 1)


def test_the_direct_share_report_sees_the_job_the_hold_removed(
    engine: Engine, data_dir: Path
) -> None:
    (data_dir / "apply-routes.toml").write_text(
        'auto_hosts = ["ashbyhq.com"]\nunresolved_hosts = ["linkedin.com"]\n', encoding="utf-8"
    )
    with engine.begin() as conn:
        _post(conn, "Jobsbridge", posted=YEARS_AGO)
        _post(conn, "Acme", posted=5)
    settings = Settings(data_dir=data_dir, config_dir=data_dir, slate_direct_share=0.5)
    tally = rank_open_postings(engine, settings, limit=10).direct_share
    assert tally is not None and tally.state == "measured"
    assert {step: n for (_, _, step), n in tally.removed.items()} == {"hidden_dormant_board": 1}
