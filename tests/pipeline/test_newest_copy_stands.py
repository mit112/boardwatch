"""T549 (D-831): of several copies of one ad nobody was given, the newest is ranked. A copy the
user was given keeps standing for the group, or the job would be handed out twice.

One employer posts one text again under a new id: the shape measured on 2026-12-26, where an ad of
today stood hidden behind a search lane's copy last seen weeks before.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, insert, select
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.cli.top_cmd import RankedResults, rank_open_postings
from boardwatch.core.clock import utcnow
from boardwatch.core.normalize import content_hash
from boardwatch.core.posting_identity import compute_identities
from boardwatch.core.settings import Settings
from boardwatch.store.applications import create_application
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.identity_queries import load_identity_inputs, write_identities
from boardwatch.store.ledger_queries import record_disposition
from boardwatch.store.owner_holds import hold_job
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queries import save_profile
from boardwatch.store.queue_state import mark_job_skipped
from boardwatch.store.tables import companies, jobs, posting_versions, postings
from tests.conftest import write_bundled_role_taxonomy

NOW = utcnow()
AD = "You will build services in Python. Python is required. We work in small teams."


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


def _copies(engine: Engine, *ages: int) -> list[tuple[int, int]]:
    """`(posting id, job id)` for one ad posted once for each age in days."""
    made: list[tuple[int, int]] = []
    with engine.begin() as conn:
        company = int(conn.execute(insert(companies).values(
            name="Acme", provider="linkedin", slug="acme", source="lane", watched=False,
        )).inserted_primary_key[0])
        for n, age in enumerate(ages):
            job = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
            seen = NOW - timedelta(days=age)
            posting = int(insert_posting(
                conn, company_id=company, job_id=job, provider_posting_id=f"p{n}",
                title="Software Engineer", normalized_title="software engineer",
                url=f"https://www.linkedin.com/jobs/view/{n}", locations_json=["Austin, TX"],
                remote_policy="onsite", posted_at=seen, updated_at=None, first_seen_at=seen,
                last_seen_at=seen, status="open", consecutive_missing=0,
                content_hash=content_hash(AD), body_text=AD,
            ))
            conn.execute(insert(posting_versions).values(
                posting_id=posting, content_hash=content_hash(AD), body_text=AD, captured_at=seen,
                capture_reason="new",
            ))
            made.append((posting, job))
        for row in load_identity_inputs(conn):
            write_identities(conn, row.posting_id, compute_identities(row), now=NOW)
    return made


def _rank(engine: Engine, data_dir: Path) -> RankedResults:
    # As the pipeline ranks: what it looks at is not marked as seen.
    return rank_open_postings(
        engine, Settings(data_dir=data_dir, config_dir=data_dir), limit=10, record_surfaced=False
    )


def test_the_newest_of_the_copies_is_ranked(engine: Engine, data_dir: Path) -> None:
    _oldest, (newest, _), _middle = _copies(engine, 60, 1, 30)

    results = _rank(engine, data_dir)

    assert [p.posting_id for p in results.visible] == [newest]
    assert results.hidden_duplicate == 2


def _delivered(engine: Engine, job: int) -> None:
    with engine.begin() as conn:
        assert record_disposition(
            conn, job, disposition="built", reason="lead_built", policy_version="pv-1", now=NOW
        )


def _applied(engine: Engine, job: int) -> None:
    with engine.begin() as conn:
        create_application(conn, job_id=job, status="applied")


def _held(engine: Engine, job: int) -> None:
    with engine.begin() as conn:
        hold_job(conn, job_id=job, reason="cap", at=NOW)


@pytest.mark.parametrize("give", [_delivered, _applied, _held])
@pytest.mark.parametrize("which", [0, 1])
def test_a_job_the_user_was_given_does_not_come_back_as_a_newer_copy(
    engine: Engine, data_dir: Path, give, which: int
) -> None:
    """Whichever copy they were given, the newest one stays hidden behind it."""
    copies = _copies(engine, 60, 30, 1)
    give(engine, copies[which][1])

    results = _rank(engine, data_dir)

    assert results.visible == []
    assert results.hidden_duplicate == 2
    assert results.hidden_handled + results.hidden_applied == 1


@pytest.mark.parametrize("word", ["skipped", "withdrawn"])
def test_a_copy_the_user_said_something_about_keeps_standing(
    engine: Engine, data_dir: Path, word: str
) -> None:
    """Neither hides the job by itself, but it is the user's word on this ad, and `regroup` refuses
    to move a posting off such a job. So a newer copy of the text does not replace it."""
    (old, job), _new = _copies(engine, 60, 1)
    with engine.begin() as conn:
        if word == "skipped":
            mark_job_skipped(conn, job_id=job, at=NOW)
        else:
            create_application(conn, job_id=job, status="withdrawn")

    results = _rank(engine, data_dir)

    assert [p.posting_id for p in results.visible] == [old]


@pytest.mark.parametrize(("given", "canonical"), [(True, 0), (False, 1)])
def test_regroup_moves_the_copies_onto_the_job_of_the_one_that_stands(
    engine: Engine, given: bool, canonical: int
) -> None:
    copies = _copies(engine, 60, 1)
    if given:
        _delivered(engine, copies[0][1])

    result = CliRunner().invoke(app, ["identities", "regroup"])

    assert result.exit_code == 0, result.output
    with engine.connect() as conn:
        assert set(conn.execute(select(postings.c.job_id)).scalars()) == {copies[canonical][1]}
