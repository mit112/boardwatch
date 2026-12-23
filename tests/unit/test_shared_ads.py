"""An aggregator ad whose text is under five or more employer names is held: a likely fake employer.

The shape is the one measured in the live store on 2026-12-23: a ring posts one ad on an aggregator
under a new company name every few days, in one city, and takes the older names down.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Connection, Engine, func, insert, select

from boardwatch.cli.top_cmd import RankedResults, rank_open_postings
from boardwatch.core.clock import utcnow
from boardwatch.core.normalize import content_hash
from boardwatch.core.posting_identity import compute_identities
from boardwatch.core.settings import Settings
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.delivery_queries import delivered_unapplied, lane_decision, queue_detail
from boardwatch.store.identity_queries import load_identity_inputs, write_identities
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queries import save_profile
from boardwatch.store.shared_ads import shared_ad_posting_ids
from boardwatch.store.tables import (
    artifacts,
    companies,
    job_dispositions,
    jobs,
    posting_versions,
    postings,
)
from tests.conftest import write_bundled_role_taxonomy

NOW = utcnow()

#: Exactly 1,000 characters, the shortest ad the rule reads.
AD = "You will build services in Python. Python is required. ".ljust(999, "x") + "."
#: Five different made-up employers.
RING = ["Quillfern", "Brasswick", "Ondavale", "Pellucid Yard", "Marrowgate"]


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


def _post(
    conn: Connection, company: str, *, text: str = AD, provider: str = "indeed",
    status: str = "open", delivered: bool = True, seen: float = 5,
    places: tuple[str, ...] = ("Boston, MA",),
) -> int:
    """One job of `company`, whose board is `provider`; `seen` is its age in days."""
    assert len(AD) == 1000
    n = int(conn.execute(select(func.count()).select_from(postings)).scalar_one())
    company_id = conn.execute(
        select(companies.c.id).where(companies.c.name == company, companies.c.provider == provider)
    ).scalar_one_or_none() or int(conn.execute(insert(companies).values(
        name=company, provider=provider, slug=f"{company}-{n}", source="lane", watched=False,
    )).inserted_primary_key[0])
    job_id = int(conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0])
    first_seen: datetime = NOW - timedelta(days=seen)
    digest = content_hash(text)
    posting_id = int(insert_posting(
        conn, company_id=company_id, job_id=job_id, provider_posting_id=f"p{n}",
        title="Software Engineer", normalized_title="software engineer",
        url=f"https://boards.test/{n}", locations_json=list(places), remote_policy="onsite",
        posted_at=first_seen, updated_at=None, first_seen_at=first_seen, last_seen_at=NOW,
        status=status, consecutive_missing=0, content_hash=digest, body_text=text,
    ))
    version_id = conn.execute(insert(posting_versions).values(
        posting_id=posting_id, content_hash=digest, body_text=text, captured_at=NOW,
        capture_reason="new",
    )).inserted_primary_key[0]
    if delivered:
        conn.execute(insert(artifacts).values(
            posting_version_id=version_id, kind="resume_tailored", uri=f"/out/{posting_id}.typ",
            generator="boardwatch.tailor", media_type="text/x-typst", meta_json={},
            created_at=NOW, run_id=None,
        ))
    return posting_id


def _held(conn: Connection) -> set[int]:
    everything = [int(i) for i in conn.execute(select(postings.c.id)).scalars()]
    return shared_ad_posting_ids(conn, everything)


# ------------------------------------------------------------------------------------ the rule


def test_five_employer_names_hold_the_ad_and_four_do_not(engine: Engine) -> None:
    with engine.begin() as conn:
        held = {_post(conn, name) for name in RING[:4]}
        assert _held(conn) == set()
        held.add(_post(conn, RING[4]))
        assert _held(conn) == held


def test_branches_of_one_franchise_each_in_its_own_city_are_not_held(engine: Engine) -> None:
    """Independent owners may honestly post their franchise's text; a ring posts in one city."""
    towns = ("Boston, MA", "Austin, TX", "Denver, CO", "Miami, FL", "Reno, NV", "Omaha, NE")
    with engine.begin() as conn:
        for name, town in zip([*RING, "Thistlemoor"], towns, strict=True):
            _post(conn, name, places=(town,))
        assert _held(conn) == set()


def test_the_five_names_are_counted_in_the_leads_own_city(engine: Engine) -> None:
    spellings = (
        ("Austin, TX",), ("Austin, Texas, United States",), ("Austin, TX, USA",), ("Austin, TX",),
        ("Austin, TX", "Dallas, TX"),
    )
    with engine.begin() as conn:
        ring = {
            _post(conn, name, places=place) for name, place in zip(RING, spellings, strict=True)
        }
        _post(conn, "Thistlemoor", places=("Boston, MA",))
        _post(conn, "Pellworth", places=())
        assert _held(conn) == ring


@pytest.mark.parametrize(
    ("fifth", "held_count"), [("Miami Lakes, FL", 0), ("Greater Miami", 5)]
)
def test_a_city_inside_a_longer_name_is_not_the_leads_city(
    engine: Engine, fifth: str, held_count: int
) -> None:
    with engine.begin() as conn:
        ring = {_post(conn, name, places=("Miami, FL",)) for name in RING[:4]}
        ring.add(_post(conn, RING[4], places=(fifth,)))
        assert _held(conn) == (ring if held_count else set())


def test_closed_postings_count_toward_the_five(engine: Engine) -> None:
    with engine.begin() as conn:
        for name in RING[:4]:
            _post(conn, name, status="closed")
        live = _post(conn, RING[4])
        assert shared_ad_posting_ids(conn, [live]) == {live}


@pytest.mark.parametrize("spelling", ["QUILLFERN", "Quillfern, Inc.", "  quillfern LLC"])
def test_one_employer_written_another_way_counts_once(engine: Engine, spelling: str) -> None:
    with engine.begin() as conn:
        for name in [*RING[:4], spelling]:
            _post(conn, name)
        assert _held(conn) == set()


@pytest.mark.parametrize("blank", ["", "   ", "!!!"])
def test_a_blank_name_is_not_an_employer(engine: Engine, blank: str) -> None:
    with engine.begin() as conn:
        for name in [*RING[:4], blank]:
            _post(conn, name)
        assert _held(conn) == set()


def test_a_job_on_an_employers_own_board_is_never_held(engine: Engine) -> None:
    with engine.begin() as conn:
        copies = {_post(conn, name) for name in RING}
        own = _post(conn, "Honest Works", provider="greenhouse")
        assert _held(conn) == copies
        assert shared_ad_posting_ids(conn, [own]) == set()


def test_a_999_character_text_is_not_held_and_a_1000_character_one_is(engine: Engine) -> None:
    short = AD[1:]
    assert (len(short), len(AD)) == (999, 1000)
    with engine.begin() as conn:
        for name in RING:
            _post(conn, name, text=short)
        long = {_post(conn, name) for name in RING}
        assert _held(conn) == long


def test_a_text_that_differs_by_one_word_is_not_the_same_ad(engine: Engine) -> None:
    with engine.begin() as conn:
        for name in RING[:4]:
            _post(conn, name)
        _post(conn, RING[4], text=AD.replace("services", "programs"))
        assert _held(conn) == set()


# ---------------------------------------------------------------------------------- the queue


def test_a_standing_lead_moves_to_review_and_the_pane_agrees_with_the_list(
    engine: Engine,
) -> None:
    """Every lead here is `eligible`, and that does not save it."""
    with engine.begin() as conn:
        ring = [_post(conn, name) for name in RING[:4]]
        fine = _post(conn, "Honest Works", text=AD.replace("services", "programs"))

    def reasons() -> dict[int, str | None]:
        with engine.connect() as conn:
            listed = {r.posting_id: lane_decision(r).reason
                      for r in delivered_unapplied(conn, skipped=set())}
            for posting_id, reason in listed.items():
                detail = queue_detail(conn, posting_id)
                assert detail is not None and lane_decision(detail.row).reason == reason
            return listed

    assert reasons() == dict.fromkeys([*ring, fine])
    with engine.begin() as conn:
        ring.append(_post(conn, RING[4]))
    assert reasons() == {**dict.fromkeys(ring, "shared_ad"), fine: None}


# ---------------------------------------------------------------------------------- the ranker


def _rank(engine: Engine, data_dir: Path, *, limit: int = 10) -> RankedResults:
    settings = Settings(data_dir=data_dir, config_dir=data_dir)
    return rank_open_postings(engine, settings, limit=limit)


def test_the_ranker_drops_it_counts_it_and_writes_no_seen_row(
    engine: Engine, data_dir: Path
) -> None:
    """Five held ads and one place: each counted as held, never as below the cutoff, and the
    place goes to the honest job."""
    with engine.begin() as conn:
        for name in RING:
            _post(conn, name, delivered=False)
        fine = _post(conn, "Honest Works", text=AD.replace("services", "programs"),
                     delivered=False, seen=20)
    results = _rank(engine, data_dir, limit=1)
    assert [p.posting_id for p in results.visible] == [fine]
    assert (results.hidden_shared_ad, results.hidden_below_cutoff) == (5, 0)
    assert results.considered == 6 == len(results.visible) + results.hidden_shared_ad
    with engine.connect() as conn:
        written = list(conn.execute(
            select(postings.c.id, job_dispositions.c.disposition)
            .join(job_dispositions, job_dispositions.c.job_id == postings.c.job_id)
        ))
    assert [(row.id, row.disposition) for row in written] == [(fine, "seen")]


def test_a_held_ad_does_not_hide_a_copy_of_itself_that_is_not_held(
    engine: Engine, data_dir: Path
) -> None:
    """Copies group by employer and text, ignoring spacing, so only the length can part them: 1,000
    characters with a doubled space, 999 without. The held one was seen first and would be kept."""
    short = AD[1:]
    long = short.replace(" ", "  ", 1)
    assert (len(short), len(long)) == (999, 1000)
    with engine.begin() as conn:
        _post(conn, "Quillfern", text=long, delivered=False, seen=80)
        for name in RING[1:]:
            _post(conn, name, text=long, delivered=False, status="closed")
        copy = _post(conn, "Quillfern", text=short, delivered=False, seen=10)
    with engine.begin() as conn:
        for row in load_identity_inputs(conn):
            write_identities(conn, row.posting_id, compute_identities(row), now=NOW)
    results = _rank(engine, data_dir)
    assert [p.posting_id for p in results.visible] == [copy]
    assert (results.hidden_shared_ad, results.hidden_duplicate) == (1, 0)
