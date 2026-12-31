"""D-846: LinkedIn's pages of the death probe are asked while the scan runs, and nothing else changes.

A wrong answer here closes a live job, so what is pinned is what an early answer may do: count once,
for the posting and the page it was asked for, on a row the sweep still chooses, after the lanes'
sightings have landed. No network: the prober is injected.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from threading import Event, Thread

import pytest
from sqlalchemy import Engine, update

from boardwatch.core.clock import utcnow
from boardwatch.core.liveness import LinkedInGuestObservation, Liveness
from boardwatch.core.models import BoardSnapshot, RawPosting
from boardwatch.pipeline.death_probe import (
    LinkedInHeadStart,
    LinkedInPage,
    linkedin_pages,
    sweep_unwatched_deaths,
)
from boardwatch.reports.run_funnel import BesideScan, DeathProbeReport
from boardwatch.scan.apply import apply_board
from boardwatch.store import tables
from boardwatch.store.application_destinations import record_application_destination
from boardwatch.store.queries import insert_run
from tests.unit.test_death_probe import (
    BODY,
    _age_the_probe,
    _company,
    _deliver_lead,
    _events,
    _posting,
    _row,
    _store,
)

Page = tuple[int, str]
WAIT = 10.0


def _page(n: int) -> str:
    return f"https://www.linkedin.com/jobs/view/{4000000000 + n}"


def _dead(posting_id: int, url: str) -> Liveness:
    return Liveness(posting_id, "dead", "linkedin_closed", "linkedin guest top card closed")


def _open(posting_id: int, url: str) -> Liveness:
    return Liveness(posting_id, "alive", "refetch_ok", "HTTP 200")


def _refused(posting_id: int, url: str) -> Liveness:
    return Liveness(posting_id, "unknown", "refetch_error", "linkedin guest HTTP 429")


def _never(posting_id: int, url: str) -> Liveness:
    raise AssertionError(f"the sweep asked {url}, which was answered already")


class Asked:
    """A prober that records each page it is asked, and answers with `answer`."""

    def __init__(self, answer: Callable[[int, str], Liveness]) -> None:
        self.answer = answer
        self.pages: list[Page] = []

    def __call__(self, posting_id: int, url: str) -> Liveness:
        self.pages.append((posting_id, url))
        return self.answer(posting_id, url)


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    return _store(tmp_path)


@pytest.fixture()
def linkedin(engine: Engine) -> int:
    return _company(engine, slug="acme", watched=False, provider="linkedin")


def _job(
    engine: Engine, company_id: int, n: int, *, strikes: int = 0, lead: bool = False
) -> int:
    job = _posting(engine, company_id, pid=f"li-{n}", url=_page(n), death_strikes=strikes)
    if lead:
        _deliver_lead(engine, job)
    return job


def _nobodys(posting_id: int, n: int) -> LinkedInPage:
    return LinkedInPage(posting_id, _page(n), held=False)


def _asked_at(engine: Engine, posting_id: int, hours_ago: float) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(tables.postings)
            .where(tables.postings.c.id == posting_id)
            .values(last_death_probe_at=utcnow() - timedelta(hours=hours_ago))
        )


def _pages(engine: Engine, *, budget: int = 50) -> list[LinkedInPage]:
    return linkedin_pages(
        engine, run_id=insert_run(engine), budget=budget, ttl_hours=20, last_hosts=(),
        ads_by_key=False,
    )


def _ran(pages: Sequence[LinkedInPage], prober: Callable[[int, str], Liveness]) -> LinkedInHeadStart:
    """A head start that had all the time it wanted."""
    lanes = Thread(target=lambda: None)
    lanes.start()
    head_start = LinkedInHeadStart(lambda: pages, prober)
    head_start.start(after=lanes)
    assert head_start._thread is not None
    head_start._thread.join(WAIT)
    assert not head_start._thread.is_alive()
    return head_start


def _sweep(
    engine: Engine,
    prober: Callable[[int, str], Liveness],
    head_start: LinkedInHeadStart | None,
    *,
    on_answer: Callable[[int, Liveness], None] | None = None,
) -> DeathProbeReport:
    return sweep_unwatched_deaths(
        engine, prober=prober, listing_prober=None, run_id=insert_run(engine), budget=50,
        company_budget=0, ttl_hours=20, linkedin_can_close=True, head_start=head_start,
        on_answer=on_answer,
    )


# --- which pages -----------------------------------------------------------------------------


def test_the_pages_are_those_the_sweep_then_asks_linkedin_in_its_order(
    engine: Engine, linkedin: int
) -> None:
    other = _company(engine, slug="other", watched=False)
    long_ago, never, employer, fresh = (_job(engine, linkedin, n) for n in range(4))
    _posting(engine, other, pid="x-1", url="https://careers.example.test/j/1")
    _asked_at(engine, long_ago, 30)  # due, and behind the one never asked
    _asked_at(engine, fresh, 1)  # inside its 20 hours
    with engine.begin() as conn:
        record_application_destination(
            conn, posting_id=employer, url="https://jobs.example.test/9", source_url=_page(2),
            evidence_ref="test", verified_at=utcnow(),
        )
    expected = [(never, _page(1)), (long_ago, _page(0))]

    assert [page[:2] for page in _pages(engine)] == expected

    asked = Asked(_open)
    _sweep(engine, asked, None)
    assert [p for p in asked.pages if "linkedin.com" in p[1]] == expected


def test_the_share_of_boards_not_scanned_yet_is_left_free(engine: Engine, linkedin: int) -> None:
    """A tenth of the budget belongs to guarded boards, and mid-scan they are not known yet."""
    ids = [_job(engine, linkedin, n) for n in range(20)]
    assert [page.posting_id for page in _pages(engine, budget=20)] == ids[:18]


# --- what an early answer may do --------------------------------------------------------------


def test_an_early_answer_is_one_strike_and_the_next_nights_closes(
    engine: Engine, linkedin: int
) -> None:
    job = _job(engine, linkedin, 1)

    first = _sweep(engine, _never, _ran(_pages(engine), _dead))
    assert _row(engine, job)[:2] == ("open", 1)
    assert (first.attempted, first.gone, first.closed_by_url) == (1, 1, 0)

    assert _pages(engine) == [], "asked again inside its 20 hours"
    _age_the_probe(engine)
    second = _sweep(engine, _never, _ran(_pages(engine), _dead))
    assert _row(engine, job)[:2] == ("closed", 2)
    assert _events(engine, job) == ["closed"]
    assert second.closed_by_url == 1


@pytest.mark.parametrize(("seen_by_a_lane", "after"), [(True, ("open", 1)), (False, ("closed", 2))])
def test_a_sighting_that_lands_after_the_answer_clears_the_old_strike_first(
    engine: Engine, linkedin: int, seen_by_a_lane: bool, after: tuple[str, int]
) -> None:
    """The lanes fetch before the first page is asked and land after it. The strike of an earlier
    night must be gone by then, or a job a lane saw tonight would close tonight."""
    job = _job(engine, linkedin, 1, strikes=1)
    early = _ran(_pages(engine), _dead)
    if seen_by_a_lane:
        apply_board(
            engine,
            BoardSnapshot(
                status="partial", url=_page(1),
                postings=[RawPosting(
                    provider_posting_id="li-1", title="Backend Engineer", url=_page(1),
                    locations=["Remote"], body_text=BODY, raw_json={},
                )],
            ),
            linkedin, insert_run(engine), "lane", "linkedin",
        )
    _sweep(engine, _never, early)
    assert _row(engine, job)[:2] == after


def test_an_answer_for_a_page_the_job_no_longer_has_is_not_used(
    engine: Engine, linkedin: int
) -> None:
    job = _job(engine, linkedin, 1, strikes=1)
    early = _ran(_pages(engine), _dead)
    employer = "https://jobs.example.test/9"
    with engine.begin() as conn:
        record_application_destination(
            conn, posting_id=job, url=employer, source_url=_page(1), evidence_ref="test",
            verified_at=utcnow(),
        )
    asked = Asked(_open)
    report = _sweep(engine, asked, early)

    assert asked.pages == [(job, employer)]
    assert _row(engine, job)[:2] == ("open", 0)
    assert report.beside_scan == BesideScan(asked=1, taken=0, seconds=0, left_due=0)


def test_an_answer_about_a_row_the_sweep_does_not_choose_changes_nothing(
    engine: Engine, linkedin: int
) -> None:
    stamped, closed = _job(engine, linkedin, 1, strikes=1), _job(engine, linkedin, 2, strikes=1)
    early = _ran(_pages(engine), _dead)
    _asked_at(engine, stamped, 1)
    with engine.begin() as conn:
        conn.execute(
            update(tables.postings).where(tables.postings.c.id == closed).values(status="closed")
        )
    report = _sweep(engine, _never, early)

    assert _row(engine, stamped)[:2] == ("open", 1)
    assert _row(engine, closed)[:2] == ("closed", 1)
    assert (report.attempted, report.gone) == (0, 0)
    assert report.beside_scan is not None and report.beside_scan.taken == 0


def test_early_and_late_answers_are_settled_and_reported_alike(
    engine: Engine, linkedin: int
) -> None:
    ids = [_job(engine, linkedin, n, lead=True) for n in range(4)]

    def guest(posting_id: int, url: str) -> Liveness:
        return replace(_dead(posting_id, url), linkedin_guest=LinkedInGuestObservation(200))

    early = _ran(_pages(engine)[:3], guest)
    settled: list[int] = []
    asked = Asked(guest)
    report = _sweep(engine, asked, early, on_answer=lambda pid, _answer: settled.append(pid))

    assert asked.pages == [(ids[3], _page(3))]
    assert sorted(settled) == ids
    assert [_row(engine, i)[:2] for i in ids] == [("open", 1)] * 4
    assert report.cost is not None and report.beside_scan is not None
    assert [(c.kind, c.asked, c.gone) for c in report.cost] == [("linkedin_guest", 4, 4)]
    assert report.linkedin_guest == {
        "attempted": 4, "http_200": 4, "http_404": 0, "other_non_200": 0, "no_response": 0
    }
    assert (report.beside_scan.asked, report.beside_scan.taken) == (3, 3)
    assert 0 < report.beside_scan.seconds <= report.cost[0].seconds


# --- a refusal is not an answer ---------------------------------------------------------------


def test_a_leads_refused_page_is_left_for_the_sweep(engine: Engine, linkedin: int) -> None:
    refused, answered = (_job(engine, linkedin, n, lead=True) for n in (1, 2))
    early = _ran(_pages(engine), lambda pid, url: (_refused if pid == refused else _open)(pid, url))
    asked = Asked(_dead)
    _sweep(engine, asked, early)

    assert asked.pages == [(refused, _page(1))]
    assert _row(engine, refused)[:2] == ("open", 1)
    assert _row(engine, answered)[:2] == ("open", 0)


def test_a_refused_page_nobody_waits_for_is_settled_as_no_answer(
    engine: Engine, linkedin: int
) -> None:
    """Left unstamped it would be the first page of every night, and two such pages would end
    every night's pass before it reached another job (D-325)."""
    refused = [_job(engine, linkedin, n, strikes=1) for n in range(2)]
    never_reached = _job(engine, linkedin, 2, strikes=1)
    report = _sweep(engine, _never, _ran(_pages(engine), _refused))

    assert [_row(engine, job)[:2] for job in refused] == [("open", 1)] * 2, "a refusal is no strike"
    assert (report.attempted, report.unknown, report.gone, report.alive) == (2, 2, 0, 0)
    assert [page.posting_id for page in _pages(engine)] == [never_reached]


@pytest.mark.parametrize(
    ("refusals", "asked", "after"),
    [
        ({0, 1, 2, 3, 4, 5}, [0, 1, 2], 0),  # among the leads: it goes on to the last of them
        ({0, 1}, [0, 1, 2], 0),  # a lead that answers after them does not bring the others back
        ({1, 2}, [0, 1, 2], 1),
        ({2, 3}, [0, 1, 2, 3], 2),  # the second refusal is on a page nobody waits for
        ({4, 5}, [0, 1, 2, 3, 4, 5], 4),
        ({0, 2, 4}, [0, 1, 2, 3, 4, 5], None),
        (set(), [0, 1, 2, 3, 4, 5], None),
    ],
)
def test_after_two_refusals_in_a_row_only_the_leads_are_asked(
    refusals: set[int], asked: list[int], after: int | None
) -> None:
    """Pages 0 to 2 are leads'."""
    pages = [LinkedInPage(n, _page(n), held=n < 3) for n in range(6)]
    prober = Asked(lambda pid, url: (_refused if pid in refusals else _open)(pid, url))
    early = _ran(pages, prober)

    assert [pid for pid, _url in prober.pages] == asked
    assert early.asked == len(asked)
    assert early.error == (
        None if after is None else
        f"no answer to 2 pages in a row, after {after} answered; "
        "from there only the jobs a lead holds"
    )


# --- when the scan has ended (T579) -----------------------------------------------------------


def _not_begun() -> LinkedInHeadStart:
    """The scan ended before the lanes let it begin."""
    early = LinkedInHeadStart(lambda: [], _never)
    early.stop()
    return early


def test_after_the_scan_linkedin_is_asked_only_for_the_jobs_a_lead_holds(
    engine: Engine, linkedin: int
) -> None:
    other = _company(engine, slug="other", watched=False)
    lead, struck_lead = _job(engine, linkedin, 1, lead=True), _job(
        engine, linkedin, 2, strikes=1, lead=True
    )
    first_look, second_look = _job(engine, linkedin, 3), _job(engine, linkedin, 4, strikes=1)
    copy = _posting(engine, other, pid="x-1", url=_page(5))  # LinkedIn's page, another source's job
    elsewhere = _posting(engine, other, pid="x-2", url="https://careers.example.test/j/1")
    resolved = _job(engine, linkedin, 6)
    employer = "https://jobs.example.test/9"
    with engine.begin() as conn:
        record_application_destination(
            conn, posting_id=resolved, url=employer, source_url=_page(6), evidence_ref="test",
            verified_at=utcnow(),
        )
    asked = Asked(_dead)
    report = _sweep(engine, asked, _not_begun())

    assert sorted(asked.pages) == sorted([
        (lead, _page(1)), (struck_lead, _page(2)), (resolved, employer),
        (elsewhere, "https://careers.example.test/j/1"),
    ])
    assert _row(engine, struck_lead)[:2] == ("closed", 2)
    assert [_row(engine, j)[:2] for j in (first_look, second_look, copy)] == [
        ("open", 0), ("open", 1), ("open", 0)
    ]
    assert {page.posting_id for page in _pages(engine)} == {first_look, second_look, copy}, (
        "still due, and the first of the next night"
    )
    assert report.beside_scan == BesideScan(asked=0, taken=0, seconds=0, left_due=3)
    assert (report.due, report.attempted, report.budget_refused) == (7, 4, 0)


def test_a_run_without_a_scan_asks_every_page(engine: Engine, linkedin: int) -> None:
    """No head start, so nothing else would ever ask for these jobs."""
    jobs = [_job(engine, linkedin, n) for n in range(3)]
    asked = Asked(_dead)
    assert _sweep(engine, asked, None).attempted == 3
    assert [pid for pid, _url in asked.pages] == jobs


def test_a_job_that_became_a_lead_while_the_scan_ran_is_asked(
    engine: Engine, linkedin: int
) -> None:
    """Who holds the job is read when the sweep chooses, not when the head start did."""
    job = _job(engine, linkedin, 1)
    early = _ran(_pages(engine), _refused)
    _deliver_lead(engine, job)
    asked = Asked(_dead)
    _sweep(engine, asked, early)
    assert asked.pages == [(job, _page(1))]


def test_the_leads_come_first_and_the_others_in_turn(engine: Engine, linkedin: int) -> None:
    """Cut anywhere, what was asked of the others is half second looks (D-851)."""
    never = [_job(engine, linkedin, n) for n in range(4)]
    struck = [_job(engine, linkedin, 10 + n, strikes=1) for n in range(2)]
    for n, job in enumerate(struck):
        _asked_at(engine, job, 90 - n)
    lead = _job(engine, linkedin, 20, lead=True)
    _asked_at(engine, lead, 30)

    pages = _pages(engine)
    assert [page.posting_id for page in pages] == [
        lead, struck[0], never[0], struck[1], never[1], never[2], never[3]
    ]
    assert [page.held for page in pages] == [True] + [False] * 6


# --- when it runs -----------------------------------------------------------------------------


def test_nothing_is_read_or_asked_before_the_lanes_have_ended() -> None:
    lanes_may_end, read, done = Event(), Event(), Event()
    lanes = Thread(target=lanes_may_end.wait, daemon=True)
    lanes.start()

    def pages() -> list[LinkedInPage]:
        read.set()
        return [_nobodys(1, 1)]

    def prober(posting_id: int, url: str) -> Liveness:
        done.set()
        return _open(posting_id, url)

    head_start = LinkedInHeadStart(pages, prober)
    head_start.start(after=lanes)
    assert not read.wait(0.2)
    lanes_may_end.set()
    assert done.wait(WAIT)
    assert head_start.finish().keys() == {(1, _page(1))}


def test_finish_waits_for_the_page_in_flight_and_no_other_is_asked() -> None:
    in_flight, may_answer = Event(), Event()

    def prober(posting_id: int, url: str) -> Liveness:
        in_flight.set()
        assert may_answer.wait(WAIT)
        return _open(posting_id, url)

    lanes = Thread(target=lambda: None)
    lanes.start()
    head_start = LinkedInHeadStart(lambda: [_nobodys(n, n) for n in range(5)], prober)
    head_start.start(after=lanes)
    assert in_flight.wait(WAIT)

    ended: list[set[Page]] = []
    finishing = Thread(target=lambda: ended.append(set(head_start.finish())), daemon=True)
    finishing.start()
    finishing.join(0.2)
    assert ended == [], "it did not wait for the page in flight"
    may_answer.set()
    finishing.join(WAIT)
    assert ended == [{(0, _page(0))}]
    assert head_start.asked == 1


def test_stopped_while_the_pages_are_read_it_asks_none() -> None:
    lanes = Thread(target=lambda: None)
    lanes.start()

    def pages() -> list[LinkedInPage]:
        head_start.stop()
        return [_nobodys(1, 1)]

    head_start = LinkedInHeadStart(pages, _never)
    head_start.start(after=lanes)
    assert head_start.finish() == {}
    assert (head_start.asked, head_start.error) == (0, None)


def test_a_fault_costs_the_head_start_and_not_the_sweep(engine: Engine, linkedin: int) -> None:
    job = _job(engine, linkedin, 1, lead=True)

    def pages() -> list[LinkedInPage]:
        raise RuntimeError("no such table")

    lanes = Thread(target=lambda: None)
    lanes.start()
    early = LinkedInHeadStart(pages, _never)
    early.start(after=lanes)
    asked = Asked(_dead)
    _sweep(engine, asked, early)

    assert early.error == "RuntimeError: no such table"
    assert asked.pages == [(job, _page(1))]
    assert _row(engine, job)[:2] == ("open", 1)
