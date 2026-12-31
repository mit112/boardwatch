"""T577 (D-851): half of LinkedIn's pages that no lead holds are second looks, at the same number of pages.

A second look closes a job, so what is pinned is which rows get one: a strike, older than the TTL,
oldest first, in the place of a first look and never in the place of a lead. No network.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, update

from boardwatch.core.clock import utcnow
from boardwatch.core.liveness import Liveness
from boardwatch.pipeline.death_probe import linkedin_pages, sweep_unwatched_deaths
from boardwatch.store import tables
from boardwatch.store.application_destinations import record_application_destination
from boardwatch.store.queries import insert_run
from tests.unit.test_death_probe import _company, _deliver_lead, _posting, _row, _store


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    return _store(tmp_path)


@pytest.fixture()
def linkedin(engine: Engine) -> int:
    return _company(engine, slug="acme", watched=False, provider="linkedin")


def _page(n: int) -> str:
    return f"https://www.linkedin.com/jobs/view/{4000000000 + n}"


def _job(engine: Engine, company_id: int, n: int, *, struck_hours_ago: float | None = None) -> int:
    posting_id = _posting(engine, company_id, pid=f"li-{n}", url=_page(n))
    if struck_hours_ago is not None:
        with engine.begin() as conn:
            conn.execute(
                update(tables.postings)
                .where(tables.postings.c.id == posting_id)
                .values(
                    death_strikes=1,
                    last_death_probe_at=utcnow() - timedelta(hours=struck_hours_ago),
                )
            )
    return posting_id


def _dead(posting_id: int, url: str) -> Liveness:
    return Liveness(posting_id, "dead", "linkedin_closed", "linkedin guest top card closed")


def _unknown(posting_id: int, url: str) -> Liveness:
    return Liveness(posting_id, "unknown", "refetch_error", "HTTP 429")


def _asked(
    engine: Engine,
    budget: int,
    answer: Callable[[int, str], Liveness] = _unknown,
    *,
    linkedin_can_close: bool = True,
    last_hosts: tuple[str, ...] = (),
) -> list[int]:
    asked: list[int] = []

    def prober(posting_id: int, url: str) -> Liveness:
        asked.append(posting_id)
        return answer(posting_id, url)

    sweep_unwatched_deaths(
        engine, prober=prober, listing_prober=None, run_id=insert_run(engine), budget=budget,
        company_budget=0, ttl_hours=20, linkedin_can_close=linkedin_can_close,
        last_hosts=last_hosts,
    )
    return asked


def test_half_of_the_pages_nobody_waits_for_are_second_looks_oldest_strike_first(
    engine: Engine, linkedin: int
) -> None:
    """The struck rows are seeded so that neither their id nor the seeding order is their age."""
    never = [_job(engine, linkedin, n) for n in range(12)]
    ages = [40.0, 90.0, 30.0, 70.0, 50.0, 60.0]
    struck = {age: _job(engine, linkedin, 100 + int(age), struck_hours_ago=age) for age in ages}

    asked = _asked(engine, 8)

    assert sorted(asked) == sorted([*never[:4], *(struck[a] for a in (90.0, 70.0, 60.0, 50.0))])


def test_an_odd_page_is_a_first_look(engine: Engine, linkedin: int) -> None:
    never = [_job(engine, linkedin, n) for n in range(9)]
    struck = [_job(engine, linkedin, 100 + n, struck_hours_ago=90 - n) for n in range(9)]

    assert sorted(_asked(engine, 7)) == sorted([*never[:4], *struck[:3]])


def test_a_strike_inside_its_ttl_is_not_asked_and_its_place_is_not_lost(
    engine: Engine, linkedin: int
) -> None:
    """Two strikes a night apart are what stands between one bad answer and a closed live job."""
    never = [_job(engine, linkedin, n) for n in range(12)]
    due = _job(engine, linkedin, 100, struck_hours_ago=20.5)
    _job(engine, linkedin, 101, struck_hours_ago=19.5)
    _job(engine, linkedin, 102, struck_hours_ago=1)

    assert sorted(_asked(engine, 8)) == sorted([*never[:7], due])


def test_no_lead_and_no_page_of_another_host_gives_up_its_place(
    engine: Engine, linkedin: int
) -> None:
    """Budget 10: two leads, four pages on another site and four LinkedIn pages no lead holds."""
    other = _company(engine, slug="other", watched=False)
    leads = [_job(engine, linkedin, n) for n in range(2)]
    for posting_id in leads:
        _deliver_lead(engine, posting_id)
    elsewhere = [
        _posting(engine, other, pid=f"o-{n}", url=f"https://careers.example.test/j/{n}")
        for n in range(4)
    ]
    never = [_job(engine, linkedin, 10 + n) for n in range(12)]
    struck = [_job(engine, linkedin, 100 + n, struck_hours_ago=90 - n) for n in range(6)]

    asked = _asked(engine, 10)

    assert len(asked) == len(set(asked)) == 10
    assert set(leads) | set(elsewhere) <= set(asked)
    assert set(asked) & set(struck) == set(struck[:2])
    assert set(asked) & set(never) == set(never[:2])


def test_a_struck_lead_is_asked_once_and_is_no_second_look(engine: Engine, linkedin: int) -> None:
    """It has the oldest strike of all, and the order asks it already."""
    lead = _job(engine, linkedin, 0, struck_hours_ago=95)
    _deliver_lead(engine, lead)
    never = [_job(engine, linkedin, 10 + n) for n in range(6)]
    struck = [_job(engine, linkedin, 100 + n, struck_hours_ago=90 - n) for n in range(4)]

    assert sorted(_asked(engine, 5)) == sorted([lead, *never[:2], *struck[:2]])


def test_second_looks_the_order_reached_by_itself_count_toward_the_half(
    engine: Engine, linkedin: int
) -> None:
    never = [_job(engine, linkedin, n) for n in range(3)]
    struck = [_job(engine, linkedin, 100 + n, struck_hours_ago=90 - n) for n in range(8)]

    # The order alone reaches one strike; the half is two.
    assert sorted(_asked(engine, 4)) == sorted([*never[:2], *struck[:2]])


def test_more_second_looks_than_half_are_left_as_they_are(engine: Engine, linkedin: int) -> None:
    never = [_job(engine, linkedin, n) for n in range(2)]
    struck = [_job(engine, linkedin, 100 + n, struck_hours_ago=90 - n) for n in range(8)]

    assert sorted(_asked(engine, 6)) == sorted([*never, *struck[:4]])


def test_a_struck_row_with_an_employers_page_is_no_second_look_at_linkedin(
    engine: Engine, linkedin: int
) -> None:
    never = [_job(engine, linkedin, n) for n in range(6)]
    resolved = _job(engine, linkedin, 100, struck_hours_ago=90)
    struck = _job(engine, linkedin, 101, struck_hours_ago=30)
    with engine.begin() as conn:
        record_application_destination(
            conn, posting_id=resolved, url="https://jobs.example.test/9", source_url=_page(100),
            evidence_ref="test", verified_at=utcnow(),
        )

    assert sorted(_asked(engine, 4)) == sorted([*never[:3], struck])


def test_without_the_guest_check_no_page_goes_to_a_second_look(
    engine: Engine, linkedin: int
) -> None:
    """The job page answers 200 for a closed job, so a second look at it would clear the strike."""
    never = [_job(engine, linkedin, n) for n in range(6)]
    _job(engine, linkedin, 100, struck_hours_ago=90)

    assert _asked(engine, 4, linkedin_can_close=False) == never[:4]


def test_the_early_choice_asks_no_page_the_sweep_leaves_out(engine: Engine, linkedin: int) -> None:
    """D-846. The early choice ends two places sooner at this budget: nine and nine of ten and ten."""
    never = [_job(engine, linkedin, n) for n in range(30)]
    struck = [_job(engine, linkedin, 100 + n, struck_hours_ago=90 - n) for n in range(30)]

    early = linkedin_pages(
        engine, run_id=insert_run(engine), budget=20, ttl_hours=20, last_hosts=(), ads_by_key=False
    )
    late = _asked(engine, 20)

    # In turn, a second look first: the end of the scan cuts this list, and what is cut must not be
    # the second looks alone (T579).
    in_turn = [i for pair in zip(struck[:9], never[:9], strict=True) for i in pair]
    assert [page.posting_id for page in early] == in_turn
    assert sorted(late) == sorted([*never[:10], *struck[:10]])


def test_a_host_asked_last_is_last_among_the_second_looks_too(
    engine: Engine, linkedin: int
) -> None:
    """D-718. Else the early choice, whose order ends sooner, takes a page the sweep leaves out."""
    last = ("uk.linkedin.com",)
    never = [_job(engine, linkedin, n) for n in range(10)]
    on_last = [
        _posting(engine, linkedin, pid=f"uk-{n}", url=_page(200 + n).replace("www", "uk"))
        for n in range(5)
    ]
    with engine.begin() as conn:
        conn.execute(
            update(tables.postings)
            .where(tables.postings.c.id.in_(on_last))
            .values(death_strikes=1, last_death_probe_at=utcnow() - timedelta(hours=90))
        )
    www = _job(engine, linkedin, 300, struck_hours_ago=30)

    early = linkedin_pages(
        engine, run_id=insert_run(engine), budget=11, ttl_hours=20, last_hosts=last,
        ads_by_key=False,
    )
    late = _asked(engine, 11, last_hosts=last)

    assert sorted(late) == sorted([*never[:6], www, *on_last[:4]])
    assert {page.posting_id for page in early} <= set(late)


def test_a_strike_of_one_night_closes_on_the_next_behind_a_longer_queue(
    engine: Engine, linkedin: int
) -> None:
    jobs = [_job(engine, linkedin, n) for n in range(20)]

    assert _asked(engine, 4, _dead) == jobs[:4]
    assert [_row(engine, i)[:2] for i in jobs[:4]] == [("open", 1)] * 4

    # Minutes later nothing of the first night is due: only first looks.
    assert _asked(engine, 4, _dead) == jobs[4:8]
    assert all(_row(engine, i)[:2] == ("open", 1) for i in jobs[:8])

    with engine.begin() as conn:
        conn.execute(
            update(tables.postings)
            .where(tables.postings.c.last_death_probe_at.is_not(None))
            .values(last_death_probe_at=utcnow() - timedelta(hours=24))
        )
    assert sorted(_asked(engine, 4, _dead)) == sorted([*jobs[8:10], *jobs[:2]])
    assert [_row(engine, i)[0] for i in jobs[:3]] == ["closed", "closed", "open"]
