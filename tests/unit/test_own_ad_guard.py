"""T544: no job is gold or silver while the employer's own ad of the same title is rejected and no
copy of it there passes. The lead is a real delivered one that is gold until its own ad is read."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.engine import Connection, Engine

from boardwatch.core.settings import load_settings
from boardwatch.delivery.api import ApiContext
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.facts import Policy
from boardwatch.eligibility.final_gate import record_gate_verdict
from boardwatch.eligibility.oracle import OracleVerdict
from boardwatch.rank.job_tiers import CONFIG_FILENAME, board_employer, load_employer_lists
from boardwatch.rank.sponsors import SponsorIndex
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.tables import companies, jobs, posting_versions, postings
from tests.conftest import as_engine_reads, write_bundled_role_taxonomy
from tests.unit.test_api_job_tier import GOLD, _lead, _tiers
from tests.unit.test_api_sponsor_seen import NEEDS, served  # noqa: F401  (a fixture)
from tests.unit.test_web_server import (
    BLOCKING_FACTS,
    BLOCKING_POLICY,
    JD_ELIGIBLE,
    JD_INELIGIBLE,
    NOW,
    _judge,
)

Served = tuple[Engine, ApiContext, Path]
Read = Callable[[Connection, int], None]
REJECTED = {"tier": "bronze", "reason": "own_ad_rejected"}
TITLE = "Software Engineer, Payments - New Grad"


@pytest.fixture(autouse=True)
def _lists(served: Served) -> None:  # noqa: F811
    _, _, config_dir = served
    write_bundled_role_taxonomy(config_dir)
    (config_dir / CONFIG_FILENAME).write_text(
        'top_employers = ["Acme", "Acme Cloud"]\n[boards]\n"Acme Cloud" = "Acme"\n'
    )


def _from_lane(conn: Connection, *, title: str = TITLE, employer: str = "Acme Inc.",
               provider: str = "linkedin", posted: int = 3) -> int:
    lead = _lead(conn, "lead", title=title, posted=posted)
    company = select(postings.c.company_id).where(postings.c.id == lead).scalar_subquery()
    conn.execute(update(companies).where(companies.c.id == company)
                 .values(name=employer, provider=provider))
    return lead


def _own(conn: Connection, key: str, *reads: Read, title: str = TITLE, status: str = "open",
         employer: str = "Acme") -> None:
    company = conn.execute(insert(companies).values(
        name=employer, provider="greenhouse", slug=f"own-{key}", source="user", watched=True,
    )).inserted_primary_key[0]
    job = conn.execute(insert(jobs).values(created_at=NOW)).inserted_primary_key[0]
    posting = insert_posting(
        conn, company_id=company, job_id=job, provider_posting_id=key, title=title,
        normalized_title=title.casefold(), url=f"https://boards.test/{key}", remote_policy="remote",
        locations_json=["Boston, MA"], first_seen_at=NOW, last_seen_at=NOW, status=status,
        consecutive_missing=0, content_hash=key, body_text=key,
    )
    conn.execute(insert(posting_versions).values(
        posting_id=posting, content_hash=key, body_text=key, captured_at=NOW, capture_reason="new",
    ))
    for read in reads:
        read(conn, int(posting))


def _bars(conn: Connection, posting: int) -> None:
    assert _judge(
        conn, posting, JD_INELIGIBLE, facts=BLOCKING_FACTS, policy=BLOCKING_POLICY
    ) == "ineligible"


def _passes(conn: Connection, posting: int) -> None:
    assert _judge(conn, posting, JD_ELIGIBLE) != "ineligible"


def _judge_bars(conn: Connection, posting: int) -> None:
    """The rules pass the ad and the final gate does not."""
    _passes(conn, posting)
    config_dir = load_settings().config_dir
    version = conn.execute(select(posting_versions.c.id).where(
        posting_versions.c.posting_id == posting)).scalar_one()
    stored = record_gate_verdict(
        conn, posting_version_id=version, jd_text=JD_INELIGIBLE,
        facts=as_engine_reads(NEEDS, config_dir), policy=Policy(), catalog=load_rules(config_dir),
        verdict=OracleVerdict(label="x", decision="ineligible", reason="work_auth",
                              evidence=JD_INELIGIBLE, confidence="high", seniority_fit="yes"),
        model="m", effort="medium", target_band="entry",
    )
    assert stored is not None


@pytest.mark.parametrize(("own", "tier"), [
    ([], GOLD),
    ([(_bars,)], REJECTED),
    ([(_judge_bars,)], REJECTED),
    ([(_bars,), (_bars,)], REJECTED),
    ([(_bars,), (_passes,)], GOLD),  # one copy that passes clears it
    ([(_bars,), ()], GOLD),          # an ad nobody has read is not a rejected one
    ([(_bars, _passes)], GOLD),      # the last reading counts
    ([(_passes, _bars)], REJECTED),
])
def test_an_aggregators_job_goes_by_the_employers_own_ads(
    served: Served, own: list[tuple[Read, ...]], tier: dict[str, str],  # noqa: F811
) -> None:
    engine, ctx, _ = served
    with engine.begin() as conn:
        lead = _from_lane(conn)
        for number, reads in enumerate(own):
            _own(conn, f"own{number}", *reads)
    assert _tiers(engine, ctx)[lead] == tier


def test_a_silver_job_is_held_to_it_too_and_a_closed_ad_still_speaks(
    served: Served,  # noqa: F811
) -> None:
    engine, ctx, _ = served
    with engine.begin() as conn:
        lead = _from_lane(conn, posted=20)
        _own(conn, "own", _bars, status="closed")
    assert _tiers(engine, ctx)[lead] == REJECTED


@pytest.mark.parametrize(("lead_title", "own_title", "same"), [
    ("New Grad 2027: Software Engineer, Payments", TITLE, True),
    ("Software Engineer I, Payments", "Software Engineer II, Payments", False),
    (TITLE, "Software Engineer, Billing - New Grad", False),
])
def test_only_an_ad_of_the_same_title_speaks(
    served: Served, lead_title: str, own_title: str, same: bool,  # noqa: F811
) -> None:
    engine, ctx, _ = served
    with engine.begin() as conn:
        lead = _from_lane(conn, title=lead_title)
        _own(conn, "own", _bars, title=own_title)
    assert _tiers(engine, ctx)[lead] == (REJECTED if same else GOLD)


@pytest.mark.parametrize(("employer", "provider", "same"), [
    ("Acme Cloud, Inc.", "linkedin", True),  # the owner's `[boards]` joins the two names
    ("Acme Inc.", "indeed", True),
    ("Acme Cloud", "greenhouse", False),     # a job read on a board of its own is that ad
])
def test_whose_jobs_are_held_to_the_employers_board(
    served: Served, employer: str, provider: str, same: bool,  # noqa: F811
) -> None:
    engine, ctx, _ = served
    with engine.begin() as conn:
        lead = _from_lane(conn, employer=employer, provider=provider)
        _own(conn, "own", _bars)
    assert _tiers(engine, ctx)[lead] == (REJECTED if same else GOLD)


def test_another_employers_ad_says_nothing(served: Served) -> None:  # noqa: F811
    engine, ctx, _ = served
    with engine.begin() as conn:
        lead = _from_lane(conn)
        _own(conn, "own", _bars, employer="Acme Foods")
    assert _tiers(engine, ctx)[lead] == GOLD


def test_two_names_of_one_employer_meet(tmp_path: Path) -> None:
    (tmp_path / CONFIG_FILENAME).write_text('[boards]\n"Acme Cloud" = "Acme"\n')
    lists = load_employer_lists(tmp_path)
    index = SponsorIndex(records={}, exclusions=frozenset(), problem=None, aliases={
        "acme": "acme services", "acme cloud ac": "acme cloud",
    })
    names = ("Acme", "Acme Inc.", "Acme Services LLC", "Acme Cloud", "Acme Cloud (AC)")
    assert {board_employer(name, index, lists) for name in names} == {"acme services"}
    assert board_employer("Acme Foods", index, lists) == "acme foods"
