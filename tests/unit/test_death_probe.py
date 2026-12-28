"""D-325: a MEASURED death closes a posting the scanner structurally cannot reach.

D-314 established that a lane-acquired posting can never close: `_process_missing` is the only
writer of `status='closed'`, it runs on `complete` snapshots only, `lane_snapshot` is always
`partial`, and lane companies are `watched=False` so the coordinator never revisits them.
Absence can never be evidence for a search-based acquirer, so the only evidence left is a
POSITIVE one — the stored URL itself answering 404/410.

What is under test here is the narrowness, not the closing. Every one of these guards is a way
the mechanism could quietly widen into the age-based close that was measured and rejected:

- only `refetch_gone` — never `refetch_gone_after_redirect`, never `refetch_error`;
- only `companies.watched = 0` — a watched board already has a correct closing path;
- only after TWO probes in different runs, mirroring `CLOSE_AFTER_MISSES = 2`;
- with its own strike column, never `consecutive_missing`, which belongs to the board path;
- with a drain on both sides: an `alive` probe and a positive board sighting each clear it.

Sensitivity is low and stated in D-325: against a control of postings the scanner PROVED closed
(n=60) this detects 4 — 6.7%, Wilson 95% CI 2.6%–15.9% — because a closed Workday requisition
still answers 200 (0/37). It returned 0 false deaths against 90 live lane postings. It almost
never lies and it almost never fires; these tests pin the first half.

No network: the prober is injected, exactly as `run_cmd` injects the real one.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, insert, select, update

from boardwatch.core.clock import utcnow
from boardwatch.core.liveness import SIGNALS, Liveness, verdict_for_eightfold_legacy_job
from boardwatch.core.models import BoardSnapshot, RawPosting
from boardwatch.core.normalize import content_hash
from boardwatch.pipeline.death_probe import (
    LISTING_ENDPOINTS,
    LISTING_SIGNALS,
    Listing,
    parse_listing,
    sweep_unwatched_deaths,
)
from boardwatch.reports.run_funnel import DeathProbeCost
from boardwatch.scan.apply import apply_board
from boardwatch.store import tables
from boardwatch.store.application_destinations import record_application_destination
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.delivery_queries import delivered_unapplied, leads_in_view
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queries import insert_run
from boardwatch.store.queue_state import mark_job_skipped
from boardwatch.store.run_funnel_queries import TAILORED_KIND

BODY = "We are hiring a backend engineer to work on Python and PostgreSQL services."


# --- the injected probers, one per liveness signal that matters here ---------------------


def _gone(posting_id: int, url: str) -> Liveness:
    """A 404/410 from the URL ASKED ABOUT. The only signal permitted to close."""
    return Liveness(
        posting_id=posting_id, verdict="dead", signal="refetch_gone", detail="HTTP 404"
    )


def _gone_after_redirect(posting_id: int, url: str) -> Liveness:
    """A 404 reached through a hop — an employer migrating ATS. Never closes."""
    return Liveness(
        posting_id=posting_id,
        verdict="unknown",
        signal="refetch_gone_after_redirect",
        detail="HTTP 404 after redirect",
    )


def _error(posting_id: int, url: str) -> Liveness:
    """A timeout, a 403 from a bot-blocker, a 5xx. Says nothing about the requisition."""
    return Liveness(
        posting_id=posting_id, verdict="unknown", signal="refetch_error", detail="timeout"
    )


def _alive(posting_id: int, url: str) -> Liveness:
    return Liveness(
        posting_id=posting_id, verdict="alive", signal="refetch_ok", detail="HTTP 200"
    )


# --- store fixtures ----------------------------------------------------------------------


def _store(tmp_path: Path) -> Engine:
    engine = get_engine(tmp_path / "data")
    ensure_schema(engine)
    return engine


# T89 split the sweep by `companies.provider`, so the provider a fixture picks now decides WHICH
# mechanism answers for its rows. `jobapps` is the default because it is the URL path's largest
# real population (2,247 of the 13,101 open rows in this class) and, being tier-3 name-keyed rows
# with no ATS behind them, it is the one provider that can never move to a list endpoint. Every
# test below that predates T89 is about the URL path, so it gets that default; the listing tests
# name `ashby` explicitly.
URL_PATH_PROVIDER = "jobapps"


def _company(
    engine: Engine,
    *,
    slug: str,
    watched: bool,
    source: str = "lane",
    provider: str = URL_PATH_PROVIDER,
) -> int:
    with engine.begin() as conn:
        return int(
            conn.execute(
                insert(tables.companies).values(
                    name=slug.title(),
                    provider=provider,
                    slug=slug,
                    source=source,
                    watched=watched,
                )
            ).inserted_primary_key[0]
        )


def _posting(
    engine: Engine,
    company_id: int,
    *,
    pid: str = "p-1",
    url: str | None = "https://boards.example.test/j/1",
    status: str = "open",
    death_strikes: int = 0,
    job_id: int | None = None,
) -> int:
    now = utcnow()
    with engine.begin() as conn:
        if job_id is None:
            job_id = int(
                conn.execute(insert(tables.jobs).values(created_at=now)).inserted_primary_key[0]
            )
        return int(
            insert_posting(conn,
                    company_id=company_id,
                    job_id=job_id,
                    provider_posting_id=pid,
                    title="Backend Engineer",
                    normalized_title="backend engineer",
                    url=url,
                    locations_json=["Remote"],
                    remote_policy="remote",
                    first_seen_at=now,
                    last_seen_at=now,
                    status=status,
                    consecutive_missing=0,
                    death_strikes=death_strikes,
                    # The REAL hash of the body the re-sighting tests replay, so `_apply_listed`
                    # emits `reopened` without also emitting a spurious `revised`.
                    content_hash=content_hash(BODY),
                    body_text=BODY,
                )
        )


def _row(engine: Engine, posting_id: int) -> tuple[str, int, object]:
    with engine.connect() as conn:
        row = conn.execute(
            select(
                tables.postings.c.status,
                tables.postings.c.death_strikes,
                tables.postings.c.closed_at,
            ).where(tables.postings.c.id == posting_id)
        ).one()
    return str(row.status), int(row.death_strikes), row.closed_at


def _events(engine: Engine, posting_id: int) -> list[str]:
    with engine.connect() as conn:
        return [
            str(r.kind)
            for r in conn.execute(
                select(tables.posting_events.c.kind)
                .where(tables.posting_events.c.posting_id == posting_id)
                .order_by(tables.posting_events.c.id)
            )
        ]


def _age_the_probe(engine: Engine, hours: int = 25) -> None:
    """Pretend `hours` passed since the last sweep, so the TTL admits the row again.

    Rewinding the stored timestamp rather than injecting a clock: the TTL predicate under test
    is the one production evaluates, and a `now` parameter would be a seam only the tests use.
    """
    with engine.begin() as conn:
        conn.execute(
            update(tables.postings)
            # Only rows that WERE probed. A row still carrying NULL has never been asked, and
            # NULL is what puts it at the head of the least-recently-probed order — backdating
            # it would erase the very distinction the round-robin test measures.
            .where(tables.postings.c.last_death_probe_at.is_not(None))
            .values(last_death_probe_at=utcnow() - timedelta(hours=hours))
        )


def _sweep(
    engine: Engine,
    prober,
    *,
    listing_prober=None,
    budget: int = 10,
    company_budget: int = 10,
    ttl_hours: int = 24,
    linkedin_can_close: bool = False,
    last_hosts: tuple[str, ...] = (),
    indeed_prober=None,
    workers: int = 1,
):
    """One sweep under its OWN `runs` row — `posting_events.run_id` is a real foreign key, so a
    synthetic id would make the `closed` event unwritable and the close silently fail.

    `listing_prober` defaults to None, which is what every URL-path test wants: no listing is
    asked for, so a test that accidentally seeded a listing-provider company reads as refused
    work rather than reaching the network.
    """
    return sweep_unwatched_deaths(
        engine,
        prober=prober,
        listing_prober=listing_prober,
        run_id=insert_run(engine),
        budget=budget,
        company_budget=company_budget,
        ttl_hours=ttl_hours,
        linkedin_can_close=linkedin_can_close,
        last_hosts=last_hosts,
        indeed_prober=indeed_prober,
        workers=workers,
    )


# --- the two-strike rule ------------------------------------------------------------------


def test_one_measured_death_does_not_close_the_posting(tmp_path: Path) -> None:
    """`CLOSE_AFTER_MISSES = 2` on the board path; one probe is one observation, not two.

    A single 404 from a CDN having a bad minute must not be able to retire a live requisition,
    and for an unwatched company there is no board enumeration to correct it afterwards.
    """
    engine = _store(tmp_path)
    posting_id = _posting(engine, _company(engine, slug="acme", watched=False))

    report = _sweep(engine, _gone)

    assert report.gone == 1
    assert report.closed == 0
    assert _row(engine, posting_id) == ("open", 1, None)
    assert _events(engine, posting_id) == []


def test_two_measured_deaths_in_different_runs_close_the_posting(tmp_path: Path) -> None:
    engine = _store(tmp_path)
    posting_id = _posting(engine, _company(engine, slug="acme", watched=False))

    _sweep(engine, _gone)
    _age_the_probe(engine)
    report = _sweep(engine, _gone)

    assert report.closed == 1
    status, strikes, closed_at = _row(engine, posting_id)
    assert status == "closed"
    assert strikes == 2
    assert closed_at is not None
    assert _events(engine, posting_id) == ["closed"]


def _unposted(posting_id: int, url: str) -> Liveness:
    """Workday's CXS 403 naming S22 — an unposted requisition."""
    return Liveness(
        posting_id=posting_id, verdict="dead", signal="workday_unposted", detail="403 S22"
    )


def test_two_workday_unposted_answers_in_different_runs_close_the_posting(
    tmp_path: Path,
) -> None:
    engine = _store(tmp_path)
    posting_id = _posting(engine, _company(engine, slug="acme", watched=False))

    first = _sweep(engine, _unposted)
    assert first.gone == 1
    assert _row(engine, posting_id) == ("open", 1, None)
    _age_the_probe(engine)
    report = _sweep(engine, _unposted)

    assert report.closed == 1
    assert _row(engine, posting_id)[:2] == ("closed", 2)
    assert _events(engine, posting_id) == ["closed"]


def _oracle_unposted(posting_id: int, url: str) -> Liveness:
    """Oracle HCM's detail resource answering an empty `items` (D-648)."""
    return Liveness(
        posting_id=posting_id, verdict="dead", signal="oracle_unposted", detail="empty items"
    )


def test_two_oracle_unposted_answers_in_different_runs_close_the_posting(
    tmp_path: Path,
) -> None:
    engine = _store(tmp_path)
    posting_id = _posting(engine, _company(engine, slug="acme", watched=False))

    first = _sweep(engine, _oracle_unposted)
    assert first.gone == 1
    assert _row(engine, posting_id) == ("open", 1, None)
    _age_the_probe(engine)
    report = _sweep(engine, _oracle_unposted)

    assert report.closed == 1
    assert _row(engine, posting_id)[:2] == ("closed", 2)
    assert _events(engine, posting_id) == ["closed"]


def test_a_recorded_destination_is_asked_instead_of_the_copy_even_when_it_says_nothing(
    tmp_path: Path,
) -> None:
    """Three closed LinkedIn copies: one whose employer page is live, one whose page says nothing,
    and one with no recorded page. Only the last can be struck, and the cost row names the host
    asked."""
    engine = _store(tmp_path)
    company = _company(engine, slug="acme", watched=False)
    ids = [
        _posting(engine, company, pid=f"p-{n}", url=f"https://copy.example.test/{n}")
        for n in (1, 2, 3)
    ]
    with engine.begin() as conn:
        for n, posting_id in enumerate(ids[:2], start=1):
            record_application_destination(
                conn, posting_id=posting_id, url=f"https://employer.example.test/{n}",
                source_url=f"https://copy.example.test/{n}", evidence_ref="test",
                verified_at=utcnow(),
            )
    answers = {
        "https://employer.example.test/1": ("alive", "refetch_ok"),
        "https://employer.example.test/2": ("unknown", "refetch_error"),
    }
    asked: list[str] = []

    def prober(posting_id: int, url: str) -> Liveness:
        asked.append(url)
        verdict, signal = answers.get(url, ("dead", "refetch_gone"))
        return Liveness(posting_id=posting_id, verdict=verdict, signal=signal, detail="x")

    report = _sweep(engine, prober)

    assert sorted(asked) == [
        "https://copy.example.test/3",
        "https://employer.example.test/1", "https://employer.example.test/2",
    ]
    assert [_row(engine, posting_id)[1] for posting_id in ids] == [0, 0, 1]
    assert {(c.host, c.asked, c.gone) for c in report.cost} == {
        ("employer.example.test", 2, 0), ("copy.example.test", 1, 1),
    }


@pytest.mark.parametrize(
    "signal",
    [
        "smartrecruiters_inactive", "eightfold_unposted", "adp_unposted", "page_marked_closed",
        "apple_unposted", "greenhouse_unposted", "board_closed",
    ],
)
def test_two_provider_resource_deaths_in_different_runs_close_the_posting(
    tmp_path: Path, signal: str
) -> None:
    """D-684: each new signal strikes exactly like the older ones, one per run."""

    def dead(posting_id: int, url: str) -> Liveness:
        return Liveness(posting_id=posting_id, verdict="dead", signal=signal, detail="x")

    engine = _store(tmp_path)
    posting_id = _posting(engine, _company(engine, slug="acme", watched=False))

    first = _sweep(engine, dead)
    assert first.gone == 1
    assert _row(engine, posting_id) == ("open", 1, None)
    _age_the_probe(engine)
    report = _sweep(engine, dead)

    assert report.closed == 1
    assert _row(engine, posting_id)[:2] == ("closed", 2)
    assert _events(engine, posting_id) == ["closed"]


@pytest.mark.parametrize(
    "signal",
    [
        "smartrecruiters_inactive", "eightfold_unposted", "adp_unposted", "page_marked_closed",
        "apple_unposted", "greenhouse_unposted", "board_closed",
    ],
)
def test_a_dead_url_closes_that_posting_and_never_its_siblings(
    tmp_path: Path, signal: str
) -> None:
    """One job, three open postings at three URLs. Only the URL the resource called dead is
    closed; each sibling is asked on its own URL and stays open while that says alive. Closing by
    `job_id` would retire live requisitions on one source's say-so (the BeaconFire case: three
    open records, one closure signal)."""
    engine = _store(tmp_path)
    company = _company(engine, slug="acme", watched=False)
    with engine.begin() as conn:
        job_id = int(
            conn.execute(insert(tables.jobs).values(created_at=utcnow())).inserted_primary_key[0]
        )
    dead_id = _posting(engine, company, pid="p-dead", url="https://x.test/dead", job_id=job_id)
    live_id = _posting(engine, company, pid="p-live", url="https://x.test/live", job_id=job_id)
    other_live_id = _posting(engine, company, pid="p-other", url="https://x.test/o", job_id=job_id)

    def answer(posting_id: int, url: str) -> Liveness:
        if url.endswith("/dead"):
            return Liveness(posting_id=posting_id, verdict="dead", signal=signal, detail="x")
        return _alive(posting_id, url)

    _sweep(engine, answer)
    _age_the_probe(engine)
    _sweep(engine, answer)

    statuses = {i: _row(engine, i)[0] for i in (dead_id, live_id, other_live_id)}
    assert statuses == {dead_id: "closed", live_id: "open", other_live_id: "open"}
    assert _events(engine, live_id) == [] and _events(engine, other_live_id) == []


def _linkedin_not_accepting(posting_id: int, url: str) -> Liveness:
    return Liveness(posting_id, "dead", "linkedin_not_accepting", "no way to apply")


def _linkedin_closed(posting_id: int, url: str) -> Liveness:
    """LinkedIn's guest top card marked closed (D-653)."""
    return Liveness(
        posting_id=posting_id, verdict="dead", signal="linkedin_closed", detail="top card closed"
    )


@pytest.mark.parametrize("answer", [_linkedin_closed, _linkedin_not_accepting])
def test_two_linkedin_closed_answers_in_different_runs_close_the_posting(
    answer: Callable[[int, str], Liveness], tmp_path: Path,
) -> None:
    engine = _store(tmp_path)
    posting_id = _posting(
        engine,
        _company(engine, slug="acme-corp", watched=False, provider="linkedin"),
        pid="4458214586",
        url="https://www.linkedin.com/jobs/view/4458214586",
    )

    first = _sweep(engine, answer)
    assert first.gone == 1
    assert _row(engine, posting_id) == ("open", 1, None)
    _age_the_probe(engine)
    report = _sweep(engine, answer)

    assert report.closed == 1
    assert _row(engine, posting_id)[:2] == ("closed", 2)
    assert _events(engine, posting_id) == ["closed"]


def test_a_gone_status_reached_through_a_redirect_never_closes(tmp_path: Path) -> None:
    """`refetch_gone_after_redirect` is the ONE signal that can disarm the whole check while
    every other number holds still: `Fetcher` follows redirects, so an employer migrating ATS
    answers 404 from a host that was never asked about. Closing on it would retire live
    requisitions in bulk, one employer at a time."""
    engine = _store(tmp_path)
    posting_id = _posting(engine, _company(engine, slug="acme", watched=False))

    _sweep(engine, _gone_after_redirect)
    _age_the_probe(engine)
    report = _sweep(engine, _gone_after_redirect)

    assert report.gone == 0
    # Counted as `unknown`, not silently absorbed: a forgiven gone-status is the one bucket
    # that can disarm this check with every other number holding still.
    assert report.unknown == 1
    assert report.closed == 0
    assert _row(engine, posting_id) == ("open", 0, None)


def test_a_transport_error_never_closes_however_often_it_repeats(tmp_path: Path) -> None:
    engine = _store(tmp_path)
    posting_id = _posting(engine, _company(engine, slug="acme", watched=False))

    for _ in range(3):
        _sweep(engine, _error)
        _age_the_probe(engine)

    assert _row(engine, posting_id) == ("open", 0, None)


def test_an_unknown_between_two_deaths_does_not_break_the_streak(tmp_path: Path) -> None:
    """Mirrors the board path exactly. There, a `failed` snapshot neither increments nor resets
    `consecutive_missing` — only a POSITIVE observation resets it (D23). An `unknown` probe is
    the same kind of non-evidence, so it leaves the counter where it stands. The alternative
    (unknown resets) disarms the check against any host that intermittently 403s."""
    engine = _store(tmp_path)
    posting_id = _posting(engine, _company(engine, slug="acme", watched=False))

    _sweep(engine, _gone)
    _age_the_probe(engine)
    _sweep(engine, _error)
    _age_the_probe(engine)
    _sweep(engine, _gone)

    assert _row(engine, posting_id)[0] == "closed"


# --- the watched=0 restriction ------------------------------------------------------------


def test_a_watched_companys_posting_is_never_probed(tmp_path: Path) -> None:
    """The honest defect predicate is `companies.watched = 0` — exactly the rows for which the
    scanner cannot produce a signal. A watched board enumerates itself every run and closes its
    own postings through `_process_missing`; probing it would add a SECOND, weaker closing path
    to a population that already has a correct one."""
    engine = _store(tmp_path)
    watched_id = _posting(
        engine, _company(engine, slug="watched", watched=True, source="registry")
    )
    unwatched_id = _posting(
        engine, _company(engine, slug="unwatched", watched=False), pid="p-2"
    )

    report = _sweep(engine, _gone)
    _age_the_probe(engine)
    _sweep(engine, _gone)

    assert report.attempted == 1
    assert _row(engine, watched_id) == ("open", 0, None)
    assert _row(engine, unwatched_id)[0] == "closed"


def test_a_closed_posting_is_not_probed_again(tmp_path: Path) -> None:
    engine = _store(tmp_path)
    _posting(engine, _company(engine, slug="acme", watched=False), status="closed")

    assert _sweep(engine, _gone).attempted == 0


# --- the drain, on both sides -------------------------------------------------------------


def test_an_alive_probe_clears_the_strike_counter(tmp_path: Path) -> None:
    """The drain this change owes itself: a strike is a suspicion, not a sentence."""
    engine = _store(tmp_path)
    posting_id = _posting(engine, _company(engine, slug="acme", watched=False))

    _sweep(engine, _gone)
    _age_the_probe(engine)
    report = _sweep(engine, _alive)
    _age_the_probe(engine)
    _sweep(engine, _gone)

    assert report.strikes_cleared == 1
    assert _row(engine, posting_id) == ("open", 1, None)  # the third probe is strike ONE again


def test_a_legacy_eightfold_200_with_its_own_id_does_not_clear_a_strike(tmp_path: Path) -> None:
    """T346: a legacy Eightfold tenant answers 200 with a closed job's own record (17 of 17
    scanner-closed, 2026-12-14), so that answer is `unknown` here too and the strike survives."""
    engine = _store(tmp_path)
    posting_id = _posting(
        engine,
        _company(engine, slug="netflix", watched=False, provider="eightfold"),
        pid="790318081427",
        url="https://explore.jobs.netflix.net/careers/job/790318081427?microsite=netflix.com",
    )

    def legacy_200(pid: int, url: str) -> Liveness:
        body = json.dumps({"id": 790318081427, "name": "Engineer"}).encode()
        return verdict_for_eightfold_legacy_job(pid, 200, body, position_id="790318081427")

    _sweep(engine, _gone)
    _age_the_probe(engine)
    report = _sweep(engine, legacy_200)

    assert report.strikes_cleared == 0
    assert _row(engine, posting_id)[:2] == ("open", 1)


def test_a_positive_board_sighting_clears_the_strike_counter(tmp_path: Path) -> None:
    """The second half of the drain, and the stronger evidence of the two: a lane that re-finds
    a posting has seen it listed, which outranks any number of probe failures. `_apply_listed`
    already resets `consecutive_missing` on every positive observation (D23); the death strike
    is reset in the same place for the same reason."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    posting_id = _posting(engine, company_id)

    _sweep(engine, _gone)
    assert _row(engine, posting_id)[1] == 1

    apply_board(
        engine,
        BoardSnapshot(
            status="partial",
            url="https://hiringcafe.example/",
            postings=[
                RawPosting(
                    provider_posting_id="p-1",
                    title="Backend Engineer",
                    url="https://boards.example.test/j/1",
                    locations=["Remote"],
                    body_text=BODY,
                    raw_json={},
                )
            ],
        ),
        company_id,
        insert_run(engine),
        scan_kind="lane",
    )

    assert _row(engine, posting_id) == ("open", 0, None)


def test_the_re_sighting_reopen_path_still_works_on_a_partial_snapshot(
    tmp_path: Path,
) -> None:
    """`_apply_listed` runs on `partial` as well as `complete` — verified in source and pinned
    here, because it is the ONLY recovery a false death has for an unwatched company. If the
    lane's `partial` snapshot could not reopen, every close this change makes would be
    permanent and the mechanism would be a quarantine with no drain."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    posting_id = _posting(engine, company_id)

    _sweep(engine, _gone)
    _age_the_probe(engine)
    _sweep(engine, _gone)
    assert _row(engine, posting_id)[0] == "closed"

    result = apply_board(
        engine,
        BoardSnapshot(
            status="partial",
            url="https://hiringcafe.example/",
            postings=[
                RawPosting(
                    provider_posting_id="p-1",
                    title="Backend Engineer",
                    url="https://boards.example.test/j/1",
                    locations=["Remote"],
                    body_text=BODY,
                    raw_json={},
                )
            ],
        ),
        company_id,
        insert_run(engine),
        scan_kind="lane",
    )

    assert result.reopened == 1
    assert _row(engine, posting_id) == ("open", 0, None)
    assert _events(engine, posting_id) == ["closed", "reopened"]


# --- TTL and budget -----------------------------------------------------------------------


def test_the_ttl_stops_a_row_being_re_probed_within_the_window(tmp_path: Path) -> None:
    """A full sweep costs ~0.97 s per probe. 471 lane rows is ~7.3 minutes of a run today and
    the class grows ~182/day, so an unbounded sweep outgrows the run itself within a month."""
    engine = _store(tmp_path)
    _posting(engine, _company(engine, slug="acme", watched=False))

    assert _sweep(engine, _error).attempted == 1
    second = _sweep(engine, _error)

    assert second.attempted == 0
    assert second.due == 0
    assert second.budget_refused == 0  # nothing was DUE, which is not the budget refusing


def test_the_ttl_admits_the_row_again_once_the_window_passes(tmp_path: Path) -> None:
    engine = _store(tmp_path)
    _posting(engine, _company(engine, slug="acme", watched=False))

    _sweep(engine, _error)
    _age_the_probe(engine, hours=25)

    assert _sweep(engine, _error).attempted == 1


def test_an_unknown_probe_still_spends_the_ttl(tmp_path: Path) -> None:
    """Otherwise one permanently-unreachable host consumes the whole budget every run and the
    rest of the class is never probed at all — a starvation that looks exactly like a healthy
    sweep from the counts alone."""
    engine = _store(tmp_path)
    _posting(engine, _company(engine, slug="acme", watched=False))

    _sweep(engine, _error)

    assert _sweep(engine, _error).attempted == 0


def test_the_budget_bounds_one_run_and_the_refusal_is_reported(tmp_path: Path) -> None:
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    for n in range(3):
        _posting(engine, company_id, pid=f"p-{n}", url=f"https://boards.example.test/j/{n}")

    report = _sweep(engine, _error, budget=2)

    assert (report.due, report.attempted, report.budget_refused) == (3, 2, 1)


def test_the_budget_takes_the_least_recently_probed_first(tmp_path: Path) -> None:
    """Round-robin, not a fixed head. Ordering by `id` would probe the same two rows every run
    for ever and the tail would never be reached, while `attempted` reported a busy sweep."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    ids = [
        _posting(engine, company_id, pid=f"p-{n}", url=f"https://boards.example.test/j/{n}")
        for n in range(3)
    ]

    _sweep(engine, _gone, budget=2)
    _age_the_probe(engine)  # every row is due again; the two probed ones carry a strike
    _sweep(engine, _gone, budget=1)

    with engine.connect() as conn:
        strikes = {
            int(r.id): int(r.death_strikes)
            for r in conn.execute(
                select(tables.postings.c.id, tables.postings.c.death_strikes)
            )
        }
    assert strikes[ids[2]] == 1, "the unprobed tail row was skipped a second time"


# --- T416: a struck row waits weeks for its second strike ------------------------------------
#
# Measured on the live store 2026-12-14 (run 3031): the URL probe asked 600 of 65,464 due rows
# and closed only 26 postings in two nights, while 2,680 open rows held ONE strike. The due set
# ordered by `held_by_a_standing_lead`, then `last_death_probe_at ASC` with NULL first, so a row
# struck yesterday — due again once its 24 h TTL lapsed — sat behind tens of thousands of
# never-asked rows and its second probe, the one that can close it, waited weeks. The fix
# reserves a bounded slice (`budget // 4`) for due rows holding a strike, least-recently-probed
# first, built exactly like the T284 reserve. A slice, not a sort key: an `unknown` answer
# keeps the strike AND re-stamps the row, so a struck row answering unknown is due again every
# 24 h and as a key would sit ahead of every unstruck row forever (`test_an_unknown_struck_pool
# _cannot_starve_unstruck_rows` pins that). The slice only reorders the due set — `_past_ttl`
# still gates every row, slice included.


def _posting_id_by_pid(engine: Engine, pid: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                select(tables.postings.c.id).where(tables.postings.c.provider_posting_id == pid)
            ).scalar_one()
        )


def _struck(engine: Engine, posting_id: int, *, hours: int = 25) -> None:
    """Give a seeded row one strike and a probe `hours` in the past: past its 24 h TTL, due."""
    with engine.begin() as conn:
        conn.execute(
            update(tables.postings)
            .where(tables.postings.c.id == posting_id)
            .values(
                death_strikes=1,
                last_death_probe_at=utcnow() - timedelta(hours=hours),
            )
        )


def test_two_struck_rows_are_asked_from_behind_forty_never_asked(tmp_path: Path) -> None:
    """The slice is the only thing that reaches these rows. Budget 8 (slice `8 // 4 = 2`),
    forty never-asked rows seeded first (lower ids, NULL probes) and two struck rows past
    TTL seeded last. Under the main order alone (`last_death_probe_at ASC` NULL-first) the
    eight slots all go to never-asked rows and neither struck row is asked — the starvation
    measured on run 3031. The slice takes both struck rows despite sitting behind the whole
    backlog. Mutation watched failing: with the slice disabled (main's code) neither struck
    row is asked."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    never_asked = [
        _posting(engine, company_id, pid=f"n-{n}", url=f"https://boards.example.test/n/{n}")
        for n in range(40)
    ]
    struck = [
        _posting(
            engine, company_id, pid=f"s-{n}", url=f"https://boards.example.test/s/{n}"
        )
        for n in range(2)
    ]
    for posting_id in struck:
        _struck(engine, posting_id)

    url = _url_prober_that_records(_error)
    report = _sweep(engine, url, budget=8)

    asked = url.asked  # type: ignore[attr-defined]
    assert set(asked) & set(struck) == set(struck), (
        "neither struck row was asked from behind the never-asked backlog"
    )
    assert (report.due, report.attempted, report.budget_refused) == (42, 8, 34)
    assert all(_row(engine, i)[1] == 0 for i in never_asked[:6])


def test_a_struck_row_is_asked_when_the_main_order_would_miss_it(tmp_path: Path) -> None:
    """Budget 4: the struck slice is `4 // 4 = 1` row. One never-asked row (lower id, NULL
    probe) and one row holding a strike whose last probe is past TTL. Under the main order
    alone the never-asked row takes the head slot; the slice asks the struck row instead —
    it is one probe from closing, and NULL-first otherwise leaves it behind the whole
    never-asked backlog for weeks."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    _posting(engine, company_id, pid="never", url="https://boards.example.test/j/never")
    struck = _posting(
        engine, company_id, pid="struck", url="https://boards.example.test/j/struck"
    )
    _struck(engine, struck)

    url = _url_prober_that_records(_error)
    report = _sweep(engine, url, budget=4)

    # Main order takes the never-asked row (and the one slice slot), the reserve takes
    # nothing (`4 // 5 = 0`). Both rows are asked; the struck row is asked by the slice, not
    # reached last by the main order's NULL-first queue.
    assert set(url.asked) == {struck, _posting_id_by_pid(engine, "never")}  # type: ignore[attr-defined]
    assert (report.due, report.attempted, report.budget_refused) == (2, 2, 0)


def test_the_struck_slice_never_overrides_the_ttl(tmp_path: Path) -> None:
    """Control: a struck row INSIDE its TTL is not due and is not asked — by the slice any
    more than by anything else; the never-asked row is. Budget 4 gives the slice a real
    slot (`4 // 4 = 1`), so the slice is live and the row is still excluded — it never
    enters the due set, slice included. The two-strike rule's 24 h separation is untouched
    by this change."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    struck = _posting(
        engine, company_id, pid="struck", url="https://boards.example.test/j/struck"
    )
    _struck(engine, struck, hours=1)
    never_asked = _posting(
        engine, company_id, pid="never", url="https://boards.example.test/j/never"
    )

    url = _url_prober_that_records(_error)
    report = _sweep(engine, url, budget=4)

    assert url.asked == [never_asked]  # type: ignore[attr-defined]
    assert (report.due, report.attempted) == (1, 1)
    assert _row(engine, struck) == ("open", 1, None)


def test_a_standing_lead_is_still_asked_before_a_struck_row(tmp_path: Path) -> None:
    """Control (T90 precedence kept): a standing-lead row holding NO strike is asked ahead
    of a struck row holding no lead. Budget 4 gives the struck slice one slot and the main
    order the rest; candidates are `[*ordered, *reserved, *struck_reserved, ...]`, so the
    lead comes first in the ask order even though the struck row rides the slice."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    struck = _posting(
        engine, company_id, pid="struck", url="https://boards.example.test/j/struck"
    )
    _struck(engine, struck)
    lead = _posting(engine, company_id, pid="lead", url="https://boards.example.test/j/lead")
    _deliver_lead(engine, lead)

    url = _url_prober_that_records(_error)
    _sweep(engine, url, budget=4)

    assert url.asked == [lead, struck]  # type: ignore[attr-defined]


def test_a_struck_row_on_a_last_host_takes_no_slice_slot(tmp_path: Path) -> None:
    """Control (outer exclusion kept): `last_hosts` rows take no slot of any reserve, the
    struck slice included, so a struck row on a listed host is asked after — never through
    — the slice. Budget 4's slice goes to the non-last-host struck row; the Indeed row is
    reached only through the main order's tail, after the plain row."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    struck = _posting(
        engine, company_id, pid="indeed", url="https://www.indeed.com/viewjob?jk=1"
    )
    _struck(engine, struck)
    other_struck = _posting(
        engine, company_id, pid="other-struck", url="https://boards.example.test/j/other"
    )
    _struck(engine, other_struck, hours=26)
    plain = _posting(
        engine, company_id, pid="plain", url="https://boards.example.test/j/plain"
    )

    url = _url_prober_that_records(_error)
    _sweep(engine, url, budget=4, last_hosts=("www.indeed.com",))

    # Budget 4: main order takes `plain` (never-asked, not demoted) and then the demoted
    # Indeed row, the slice takes `other_struck` — the only struck row not excluded — but
    # candidates are `[*ordered, *reserved, *struck_reserved, ...]`, so the slice row is
    # asked LAST regardless. What "takes no slice slot" means observably: the Indeed row
    # is not in the slice, so the slice slot went to `other_struck`, and `plain` (not
    # demoted, never-asked) is asked by the main order ahead of the demoted row.
    assert set(url.asked) == {plain, other_struck, struck}  # type: ignore[attr-defined]
    assert url.asked[0] == plain  # type: ignore[attr-defined]


def test_a_row_struck_on_night_one_closes_on_night_two_despite_the_backlog(
    tmp_path: Path,
) -> None:
    """End to end, through the SLICE, oversubscribed. Night 1: the whole class answers gone
    once and every row earns its first strike. Night 2, clock past the TTL and the backlog
    grown to forty fresh never-asked rows: budget 8 gives the struck slice `8 // 4 = 2`
    rows — the two longest-unasked struck rows, `backlog[0]` and `backlog[1]` by id — each
    earning its second strike and closing, while all eight slots would otherwise go to
    fresh rows. The target is one of the remaining struck rows; it closes on a later night
    once the slice reaches it, which is the guarantee T416 actually makes: its second
    strike arrives within `ceil(struck_pool / slice)` due nights, not weeks behind the
    never-asked backlog. On main's code (no slice) night 2 asks eight fresh rows, nothing
    closes, and this test fails at the exact-slot assertion below."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    backlog = [
        _posting(engine, company_id, pid=f"b-{n}", url=f"https://boards.example.test/b/{n}")
        for n in range(5)
    ]
    target = _posting(
        engine, company_id, pid="target", url="https://boards.example.test/j/target"
    )

    url = _url_prober_that_records(_gone)
    _sweep(engine, url, budget=6)
    assert _row(engine, target) == ("open", 1, None)
    assert _row(engine, backlog[0]) == ("open", 1, None)
    for posting_id in backlog:
        assert _row(engine, posting_id)[1] == 1
    # Night 2: move every recorded probe past the TTL, then grow the backlog with FORTY fresh
    # never-asked rows, so the night-2 budget (8) is far smaller than the due set (46) and
    # the main order alone would ask only never-asked rows. Oversubscribed on purpose: with
    # a small backlog the main order reaches struck rows anyway and the slice is untested.
    _age_the_probe(engine)
    fresh = [
        _posting(engine, company_id, pid=f"f-{n}", url=f"https://boards.example.test/f/{n}")
        for n in range(40)
    ]

    night_two = _url_prober_that_records(_gone)
    report = _sweep(engine, night_two, budget=8)

    asked = night_two.asked  # type: ignore[attr-defined]
    # Night 2's eight slots, exact: reserve 1 (`fresh[0]`, lowest-id never-asked), slice 2
    # (`backlog[0]`, `backlog[1]` — longest-unasked struck rows; every aged probe shares one
    # timestamp, so id breaks the tie), main 5 (the next five fresh never-asked rows by
    # NULL/id). Every asked row answers gone, so the two slice rows earn their second strike
    # and close, and `report.closed == 2` is the slice's whole contribution: without it
    # (main's code) all eight slots go to fresh rows and nothing closes. `backlog[2..4]`,
    # `target` and `fresh[6..]` stay unasked.
    assert set(asked) == {fresh[0], backlog[0], backlog[1], *fresh[1:6]}
    assert _row(engine, backlog[0])[:2] == ("closed", 2)
    assert _row(engine, backlog[1])[:2] == ("closed", 2)
    assert _row(engine, fresh[0])[1] == 1
    assert _row(engine, target) == ("open", 1, None)
    assert report.closed == 2, "only the two slice rows closed on night 2"

    # The target is still open at one strike after night 2. Each further night at budget 4
    # gives the slice one slot — the longest-unasked struck row still open, `backlog[2]`,
    # then `backlog[3]`, then `backlog[4]`, then the target — so the target closes four
    # nights later however deep the forty-row backlog still is. That bounded wait is the
    # guarantee; on main's code the slice slot does not exist and the target waits behind
    # the whole backlog indefinitely.
    closed_by_slice: list[int] = [backlog[0], backlog[1]]
    for _night in range(6):
        _age_the_probe(engine)
        night = _url_prober_that_records(_gone)
        _sweep(engine, night, budget=4)
        for posting_id in (*backlog, target):
            if _row(engine, posting_id)[0] == "closed" and posting_id not in closed_by_slice:
                closed_by_slice.append(posting_id)
        if _row(engine, target)[0] == "closed":
            break
    assert closed_by_slice == [*backlog, target]
    assert _row(engine, target)[:2] == ("closed", 2)
    assert _events(engine, target) == ["closed"]


def test_an_unknown_struck_pool_cannot_starve_unstruck_rows(tmp_path: Path) -> None:
    """The defect a strike KEY would create, and why the fix is a bounded SLICE.

    An `unknown` answer keeps the strike AND re-stamps the row, so a struck row that keeps
    answering unknown is due again every 24 h. As a sort key every such row would sit ahead
    of every unstruck row in the main order, forever — the pool (LinkedIn: 1,431 struck
    rows, ~38% unknown; IBM: 23 of 23) can exceed the main budget and take it permanently,
    so previously-probed rows with no strike are never re-checked again. That breaks the
    D-325 round-robin.

    Budget 8, pool deeper than the budget (20 struck rows, as live). The unstruck rows are
    the OLDEST due rows in the store (probed 100 h ago; the pool 50 h ago), so the main
    order asks them first — unless a strike key floats the whole pool ahead of them. The
    slice asks its two struck rows and the main order asks the tail row and then the
    unstruck three. With a key, all seven main slots go to struck rows and no unstruck
    row is asked. `unknown` is the steady state: no strike moves, nothing closes.
    """
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    stuck: list[int] = []
    for n in range(20):
        posting_id = _posting(
            engine, company_id, pid=f"s-{n}", url=f"https://boards.example.test/s/{n}"
        )
        _struck(engine, posting_id, hours=50)
        stuck.append(posting_id)
    unstruck = [
        _posting(engine, company_id, pid=f"u-{n}", url=f"https://boards.example.test/u/{n}")
        for n in range(3)
    ]
    with engine.begin() as conn:
        for posting_id in unstruck:
            conn.execute(
                update(tables.postings)
                .where(tables.postings.c.id == posting_id)
                .values(last_death_probe_at=utcnow() - timedelta(hours=100))
            )
    _posting(engine, company_id, pid="tail", url="https://boards.example.test/j/tail")

    url = _url_prober_that_records(_error)
    _sweep(engine, url, budget=8)
    asked = url.asked  # type: ignore[attr-defined]

    assert set(asked) & set(unstruck) == set(unstruck), (
        "unstruck previously-probed rows were starved by the unknown pool"
    )
    # unknown never strikes, never closes: every stuck row still holds exactly one,
    # and the unstruck rows hold none.
    assert all(_row(engine, i)[1] == 1 for i in stuck)
    assert all(_row(engine, i)[1] == 0 for i in unstruck)


def test_a_budget_of_zero_reports_the_whole_class_as_refused(tmp_path: Path) -> None:
    """A disarmed sweep must read as refused work, never as a clean corpus."""
    engine = _store(tmp_path)
    _posting(engine, _company(engine, slug="acme", watched=False))

    report = _sweep(engine, _gone, budget=0)

    assert (report.attempted, report.gone, report.budget_refused) == (0, 0, 1)


def test_a_posting_with_no_url_is_counted_rather_than_silently_skipped(
    tmp_path: Path,
) -> None:
    """`postings.url` is nullable, and a row with no URL can never be probed by ANY future
    version of this check. Dropping it from the predicate would hide a permanently unreachable
    slice inside a sweep that reports itself complete."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    _posting(engine, company_id, pid="p-none", url=None)
    _posting(engine, company_id, pid="p-empty", url="")

    report = _sweep(engine, _gone)

    assert report.attempted == 0
    assert report.unprobeable == 2


# --- T89: the ATS list-API half -----------------------------------------------------------
#
# The URL half is not merely insensitive on a registry ATS, it is INVERTED. Probed live
# 2026-09-17 against postings a hand pre-flight had found dead: `jobs.ashbyhq.com` answers HTTP
# 200 with a 9,144-byte empty shell, and `job-boards.greenhouse.io` answers 302 -> 200. Both map
# to `refetch_ok` -> `alive`, which takes the drain branch and ZEROES the strikes the row had
# already earned. So the tests below assert two things at once: that membership of the company's
# own listing is asked about, and that the URL prober is not asked at all for those rows.


def _listing(*ids: str):  # type: ignore[no-untyped-def]
    """A stub list endpoint that publishes exactly `ids`, and records who it was asked about."""
    asked: list[tuple[int, str, str]] = []

    def probe(company_id: int, provider: str, slug: str) -> Listing:
        asked.append((company_id, provider, slug))
        return Listing(company_id, frozenset(ids), f"{len(ids)} listed")

    probe.asked = asked  # type: ignore[attr-defined]
    return probe


def _listing_unreachable(detail: str = "HTTP 500"):  # type: ignore[no-untyped-def]
    """A board that did not answer: a 5xx, a transport fault, an unparseable body."""

    def probe(company_id: int, provider: str, slug: str) -> Listing:
        return Listing(company_id, None, detail)

    return probe


def _url_prober_that_records(inner):  # type: ignore[no-untyped-def]
    """Wraps a URL prober so a test can assert which posting ids it was offered."""
    asked: list[int] = []

    def probe(posting_id: int, url: str) -> Liveness:
        asked.append(posting_id)
        return inner(posting_id, url)

    probe.asked = asked  # type: ignore[attr-defined]
    return probe


def test_an_absent_id_strikes_while_a_listed_one_is_cleared(tmp_path: Path) -> None:
    """The mechanism, in one assertion each way. The listing is the positive observation the URL
    can no longer supply for these providers, and it drains as well as it strikes — a row the
    board still publishes has been SEEN listed, which is the same evidence `_apply_listed` acts
    on and it outranks any number of earlier suspicions."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False, provider="ashby")
    listed = _posting(engine, company_id, pid="listed", death_strikes=1)
    dropped = _posting(engine, company_id, pid="dropped")

    url = _url_prober_that_records(_gone)
    report = _sweep(engine, url, listing_prober=_listing("listed"))

    assert report.listing_absent == 1
    assert report.listing_present == 1
    assert report.strikes_cleared == 1
    assert _row(engine, dropped) == ("open", 1, None)
    assert _row(engine, listed) == ("open", 0, None)
    # And the URL half never saw them: one row, one signal (D-325 narrowing 4).
    assert url.asked == []  # type: ignore[attr-defined]
    assert (report.due, report.attempted) == (0, 0)


def test_a_second_listing_without_the_id_closes_the_posting(tmp_path: Path) -> None:
    """Two strikes in different runs, `CLOSE_AFTER_MISSES` reused — the same bar the URL half
    and the board path both clear. One absence from one listing is one observation: a provider
    mid-deploy can drop a requisition from its own API for a minute, and for an unwatched
    company there is no board enumeration to correct a premature close afterwards."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False, provider="ashby")
    dropped = _posting(engine, company_id, pid="dropped")

    first = _sweep(engine, _gone, listing_prober=_listing("listed"))
    assert first.closed == 0
    _age_the_probe(engine)
    report = _sweep(engine, _gone, listing_prober=_listing("listed"))

    assert (report.closed_by_listing, report.closed_by_url, report.closed) == (1, 0, 1)
    status, strikes, closed_at = _row(engine, dropped)
    assert (status, strikes) == ("closed", 2)
    assert closed_at is not None
    assert _events(engine, dropped) == ["closed"]


def test_a_board_that_does_not_answer_moves_no_counter(tmp_path: Path) -> None:
    """`unknown` neither increments nor resets, mirroring an `unknown` URL probe and the board
    path's `failed` snapshot (D23). A 5xx, a timeout or a rate limit is not evidence about any
    requisition — and if it reset, one flaky hour would disarm the check for the whole fleet
    behind that host, which is every tenant of the provider."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False, provider="ashby")
    struck = _posting(engine, company_id, pid="struck", death_strikes=1)
    clean = _posting(engine, company_id, pid="clean")

    for _ in range(3):
        report = _sweep(engine, _gone, listing_prober=_listing_unreachable())
        _age_the_probe(engine)

    assert report.listing_unknown == 2
    assert (report.listing_absent, report.listing_present, report.closed) == (0, 0, 0)
    assert _row(engine, struck) == ("open", 1, None)
    assert _row(engine, clean) == ("open", 0, None)


def test_an_empty_listing_for_a_company_holding_open_rows_is_unknown(tmp_path: Path) -> None:
    """Mirrors `scan/apply.py::_empty_complete_is_evidence_of_nothing` exactly. The sweep only
    asks about companies that HOLD open rows, so a board publishing nothing is a board whose
    answer is broken, not a board that emptied — and reading it as "every row absent" would
    retire an entire employer on one bad deploy at the provider. None of the 60 companies
    measured live answered empty, which is precisely why the case needs a test rather than a
    field observation."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False, provider="ashby")
    a = _posting(engine, company_id, pid="a", death_strikes=1)
    b = _posting(engine, company_id, pid="b")

    report = _sweep(engine, _gone, listing_prober=_listing())

    assert report.listing_unknown == 2
    assert report.listing_absent == 0
    assert _row(engine, a) == ("open", 1, None)
    assert _row(engine, b) == ("open", 0, None)


def test_an_unwatched_row_with_no_list_endpoint_is_still_url_probed(tmp_path: Path) -> None:
    """CONTROL. `jobapps` rows are tier-3 name-keyed rows with no ATS behind them — 2,247 of the
    open rows in this class — and there is no list endpoint they could ever move to. They must
    keep the only mechanism they have."""
    engine = _store(tmp_path)
    posting_id = _posting(engine, _company(engine, slug="acme", watched=False))

    listing = _listing("anything")
    report = _sweep(engine, _gone, listing_prober=listing)
    _age_the_probe(engine)
    _sweep(engine, _gone, listing_prober=listing)

    assert (report.due, report.attempted, report.gone) == (1, 1, 1)
    assert report.companies_due == 0
    assert listing.asked == []  # type: ignore[attr-defined]
    assert _row(engine, posting_id)[0] == "closed"


def test_a_watched_companys_listing_is_never_asked(tmp_path: Path) -> None:
    """The listing half of `test_a_watched_companys_posting_is_never_probed`. `watched = 1` is
    precisely the population that already enumerates its own board every run and closes its own
    postings through `_process_missing` — and for these three providers the sweep would be
    reading the SAME endpoint the scan already read, then writing a second, weaker verdict into
    a column the scan owns."""
    engine = _store(tmp_path)
    watched = _posting(
        engine,
        _company(engine, slug="watched", watched=True, source="registry", provider="ashby"),
        pid="dropped",
    )
    unwatched = _posting(
        engine,
        _company(engine, slug="unwatched", watched=False, provider="ashby"),
        pid="dropped",
    )

    listing = _listing("listed")
    report = _sweep(engine, _gone, listing_prober=listing)
    _age_the_probe(engine)
    _sweep(engine, _gone, listing_prober=listing)

    assert report.companies_due == 1
    # Both sweeps share the stub, so the SET is the assertion: the watched slug must never
    # appear, however many times the unwatched one does.
    assert {slug for _, _, slug in listing.asked} == {"unwatched"}  # type: ignore[attr-defined]
    assert _row(engine, watched) == ("open", 0, None)
    assert _row(engine, unwatched)[0] == "closed"


def test_the_company_budget_bounds_one_run_and_the_refusal_is_reported(
    tmp_path: Path,
) -> None:
    """The listing budget counts COMPANIES, because that is what one GET buys. A sweep that
    refuses work must read as refused work, never as a clean corpus."""
    engine = _store(tmp_path)
    for slug in ("one", "two"):
        _posting(
            engine,
            _company(engine, slug=slug, watched=False, provider="ashby"),
            pid=f"{slug}-1",
        )

    listing = _listing("listed")
    report = _sweep(engine, _gone, listing_prober=listing, company_budget=1)

    assert (report.companies_due, report.companies_attempted, report.companies_refused) == (
        2,
        1,
        1,
    )
    assert len(listing.asked) == 1  # type: ignore[attr-defined]


def test_no_listing_prober_reports_the_whole_company_set_as_refused(tmp_path: Path) -> None:
    """The same direction `death_probe_budget = 0` takes on the URL path. A half that did not
    run must not report zero absent rows, which would read as a board that listed everything."""
    engine = _store(tmp_path)
    _posting(engine, _company(engine, slug="acme", watched=False, provider="ashby"), pid="x")

    report = _sweep(engine, _gone, listing_prober=None)

    assert (report.companies_due, report.companies_attempted, report.companies_refused) == (
        1,
        0,
        1,
    )
    assert (report.listing_absent, report.listing_present, report.listing_unknown) == (0, 0, 0)


def _set_probe_age(engine: Engine, company_id: int, hours: int) -> None:
    """Backdate every ALREADY-PROBED row of one company. Rows still carrying NULL keep it —
    that is the distinction the queue test measures."""
    with engine.begin() as conn:
        conn.execute(
            update(tables.postings)
            .where(
                tables.postings.c.company_id == company_id,
                tables.postings.c.last_death_probe_at.is_not(None),
            )
            .values(last_death_probe_at=utcnow() - timedelta(hours=hours))
        )


def test_a_company_holding_a_never_asked_row_is_due_and_sorts_first(tmp_path: Path) -> None:
    """SQL `min()` SKIPS nulls, and that one fact breaks the queue in both directions if it is
    not handled explicitly.

    `fresh` was asked an hour ago and then a lane added a row to it, so it holds one never-asked
    posting; `stale` was asked 100 hours ago and holds nothing new. Ordering or admitting by
    `min(last_death_probe_at)` alone reads `fresh` as "asked an hour ago" — it is neither due nor
    ahead in the queue — and the new posting is never answered about while
    `companies_attempted` reports a busy sweep. Both halves are pinned by one assertion: drop
    the never-asked term from the HAVING and `fresh` is not due at all; drop it from the
    ORDER BY and `stale` takes the single-company budget.
    """
    engine = _store(tmp_path)
    fresh = _company(engine, slug="fresh", watched=False, provider="ashby")
    stale = _company(engine, slug="stale", watched=False, provider="ashby")
    _posting(engine, fresh, pid="fresh-1")
    _posting(engine, stale, pid="stale-1")

    _sweep(engine, _gone, listing_prober=_listing_unreachable())
    _set_probe_age(engine, fresh, hours=1)
    _set_probe_age(engine, stale, hours=100)
    _posting(engine, fresh, pid="fresh-2")  # a lane adds a row: `last_death_probe_at` is NULL

    listing = _listing("fresh-1", "fresh-2")
    report = _sweep(engine, _gone, listing_prober=listing, company_budget=1)

    assert report.companies_due == 2
    assert [slug for _, _, slug in listing.asked] == [  # type: ignore[attr-defined]
        "fresh"
    ], "a company holding a never-asked row must be due and must sort ahead of an older one"


def test_the_listing_signals_are_a_closed_catalog() -> None:
    """Compared by NAME at the decision site, never by string-matching a message, and OWNED
    HERE rather than added to `core/liveness.py`'s `SIGNALS`: that catalog is paired one-to-one
    with a `dead`/`alive`/`unknown` verdict which a listing answer has no way to carry, and
    adding a member nothing on that path can emit is the bucket-that-cannot-be-audited its own
    docstring forbids."""
    assert set(LISTING_SIGNALS) == {"listing_absent", "listing_present", "listing_unknown"}
    assert set(LISTING_SIGNALS).isdisjoint(SIGNALS)


def test_every_listing_provider_declares_a_working_payload_shape() -> None:
    """The catalog decides which rows LEAVE the URL path, so an entry whose shape is wrong
    strands its whole population in `listing_unknown` with nothing else moving. The three
    shapes are two: ashby and greenhouse publish `{"jobs": [...]}`, lever publishes the bare
    array."""
    assert set(LISTING_ENDPOINTS) == {"ashby", "greenhouse", "lever"}
    for provider, (template, root) in LISTING_ENDPOINTS.items():
        assert "{slug}" in template, provider
        body = json.dumps({root: [{"id": 7}]} if root else [{"id": 7}]).encode()
        # `str(...)`, matching what every provider's `parse_job` wrote into
        # `postings.provider_posting_id`: a numeric greenhouse id must still compare equal.
        assert parse_listing(1, body, root=root).ids == frozenset({"7"})


def test_an_unparseable_listing_is_unknown_rather_than_empty() -> None:
    """The distinction the whole fail-safe direction rests on: `None` (no usable answer) is not
    `frozenset()` (answered nothing), and neither may be read as "every row absent"."""
    assert parse_listing(1, b"<html>rate limited</html>", root="jobs").ids is None
    assert parse_listing(1, b'{"postings": []}', root="jobs").ids is None
    assert parse_listing(1, b'{"jobs": "nope"}', root="jobs").ids is None
    assert parse_listing(1, b'{"jobs": []}', root="jobs").ids == frozenset()
    # An id-less row is skipped, not counted, mirroring `providers/base.py::count_listed_ids`:
    # a row we cannot key is one we could never have stored, so it neither confirms nor denies.
    assert parse_listing(1, b'{"jobs": [{"title": "x"}, {"id": 9}]}', root="jobs").ids == (
        frozenset({"9"})
    )



def test_a_board_that_does_not_answer_still_spends_its_TTL(tmp_path: Path) -> None:  # noqa: N802
    """The listing half of `test_an_unknown_probe_still_spends_the_ttl`, and the sharper of the
    two: on this path an unstamped row makes its whole COMPANY due again, because a company is
    due when any of its open rows has never been asked. A board that is permanently broken would
    then consume the company budget every run for ever and the rest of the class would never be
    reached — a starvation indistinguishable from a healthy sweep if only `companies_attempted`
    is read.

    Caught by mutation: setting `last_death_probe_at` to NULL on the listing write left every
    other test in this file green.
    """
    engine = _store(tmp_path)
    broken = _company(engine, slug="broken", watched=False, provider="ashby")
    _posting(engine, broken, pid="broken-1")
    waiting = _company(engine, slug="waiting", watched=False, provider="ashby")
    _posting(engine, waiting, pid="waiting-1")

    listing = _listing_unreachable()
    first = _sweep(engine, _gone, listing_prober=listing, company_budget=1)
    second = _sweep(engine, _gone, listing_prober=listing, company_budget=1)

    assert first.companies_attempted == 1
    # Within the TTL the answered company is no longer due, so the budget reaches the OTHER one
    # instead of re-asking the board that just failed.
    assert second.companies_due == 1
    assert second.companies_attempted == 1
    assert second.listing_unknown == 1


# --- T90: the sweep reaches the rows the owner is actually looking at ----------------------
#
# Run 433 logged `death probe: 50 of 13101 due probed … 13051 refused by budget`. The URL
# path's order is `last_death_probe_at ASC NULLS FIRST, id ASC`, so the sweep walks the oldest
# ids first and a row a lane delivered this week is reached in roughly 260 runs. Of the 400
# leads in the apply lane that day, 393 had never been probed and 300 sat on unwatched
# companies; two of the six genuine apply-lane misses in the owner's pre-flight were dead rows
# the sweep had never reached. The delivery queue drains `_closed` automatically (D-383), so a
# standing lead is the one row whose death the owner FEELS.
#
# The control for this whole block is `test_the_budget_takes_the_least_recently_probed_first`
# above: with no standing leads anywhere the round-robin must be untouched, because the D-325
# ordering comment is still the reason this cannot become "probe the same head every run".


def _deliver_lead(engine: Engine, posting_id: int) -> None:
    """Make an existing posting a STANDING lead — the two rows `delivered_unapplied` joins out
    of, and nothing else.

    Not `tests/unit/test_delivery_queue.py::_deliver`: that helper mints its OWN company and
    posting (watched, `source='user'`, plus a disk folder, a stored profile and an evaluation),
    and what these tests need is a lead attached to a posting THIS file already seeded under an
    unwatched company with a known id. The seed is therefore counted once through the queue's
    own reader in `test_the_seeded_lead_is_a_standing_lead_by_the_queues_own_reader` — an
    ordering assertion is silently satisfiable by a seed that created no lead at all.
    """
    run_id = insert_run(engine)
    now = utcnow()
    with engine.begin() as conn:
        version_id = int(
            conn.execute(
                insert(tables.posting_versions).values(
                    posting_id=posting_id,
                    content_hash=content_hash(BODY),
                    body_text=BODY,
                    captured_at=now,
                    run_id=run_id,
                    capture_reason="new",
                )
            ).inserted_primary_key[0]
        )
        conn.execute(
            insert(tables.artifacts).values(
                posting_version_id=version_id,
                kind=TAILORED_KIND,
                uri=f"file:///tailored-{posting_id}.typ",
                generator="boardwatch.tailor",
                media_type="text/x-typst",
                meta_json={"pdf_uri": f"file:///tailored-{posting_id}.pdf"},
                created_at=now,
                run_id=run_id,
            )
        )


def _job_id(engine: Engine, posting_id: int) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                select(tables.postings.c.job_id).where(tables.postings.c.id == posting_id)
            ).scalar_one()
        )


def _last_probe(engine: Engine, posting_id: int) -> object:
    with engine.connect() as conn:
        return conn.execute(
            select(tables.postings.c.last_death_probe_at).where(
                tables.postings.c.id == posting_id
            )
        ).scalar_one()


def test_the_seeded_lead_is_a_standing_lead_by_the_queues_own_reader(tmp_path: Path) -> None:
    """The fixture guard for every ordering assertion below.

    An order is satisfiable by accident: if `_deliver_lead` seeded nothing the queue can see,
    the priority key would be constant, the existing `id ASC` order would decide, and the
    assertions would still have to be read as evidence. So the seed is counted through
    `delivered_unapplied` itself — the reader production's priority is built on — rather than
    through the sweep that consumes it.
    """
    engine = _store(tmp_path)
    posting_id = _posting(engine, _company(engine, slug="acme", watched=False))
    _deliver_lead(engine, posting_id)

    with engine.connect() as conn:
        assert {row.posting_id for row in delivered_unapplied(conn, skipped=set())} == {
            posting_id
        }
        on_the_list, set_aside = leads_in_view(conn)
        assert on_the_list | set_aside == {_job_id(engine, posting_id)}


def test_a_standing_lead_is_url_probed_before_an_older_row_nobody_holds(tmp_path: Path) -> None:
    """The URL path, at a budget of one. Three due rows, ids ascending, the HIGHEST holding the
    lead: today `last_death_probe_at ASC NULLS FIRST, id ASC` takes the lowest id and the lead
    waits for the sweep to walk the whole class."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    ids = [
        _posting(engine, company_id, pid=f"p-{n}", url=f"https://boards.example.test/j/{n}")
        for n in range(3)
    ]
    _deliver_lead(engine, ids[-1])

    url = _url_prober_that_records(_gone)
    report = _sweep(engine, url, budget=1)

    assert (report.due, report.attempted, report.budget_refused) == (3, 1, 2)
    assert url.asked == [ids[-1]]  # type: ignore[attr-defined]


def test_the_priority_is_applied_before_the_budget_not_after_it(tmp_path: Path) -> None:
    """The reason the sort key is SQL and not a re-sort of the fetched rows: a Python-side
    re-ordering of a `LIMIT`ed result would rank only the rows the limit already admitted, and
    a lead sitting past the budget's edge would be cut before the priority ever saw it.

    Ten due rows, the lead LAST by id, a budget of one — so the lead is outside any window an
    unprioritised `LIMIT 1` could return.
    """
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    ids = [
        _posting(engine, company_id, pid=f"p-{n}", url=f"https://boards.example.test/j/{n}")
        for n in range(10)
    ]
    _deliver_lead(engine, ids[-1])

    url = _url_prober_that_records(_gone)
    _sweep(engine, url, budget=1)

    assert url.asked == [ids[-1]]  # type: ignore[attr-defined]


def test_a_linkedin_lead_does_not_take_the_budget_from_a_row_that_can_close(
    tmp_path: Path,
) -> None:
    """Without the guest probe (the LinkedIn lane off), a job-view page almost never answers gone
    (0 of 7,106 `linkedin` rows ever closed),
    and job-apps' LinkedIn finds now become standing leads. At a budget of one, a LinkedIn row
    HOLDING a lead is asked after a row nobody holds on a host that can close -- the lead
    priority alone would spend the budget on the LinkedIn row every run."""
    engine = _store(tmp_path)
    other = _posting(engine, _company(engine, slug="acme", watched=False), pid="p-1")
    linkedin_row = _posting(
        engine,
        _company(engine, slug="jobapps:acme", watched=False, provider="linkedin"),
        pid="4458214586",
        url="https://www.linkedin.com/jobs/view/4458214586",
    )
    _deliver_lead(engine, linkedin_row)

    url = _url_prober_that_records(_alive)
    _sweep(engine, url, budget=1)

    assert url.asked == [other]  # type: ignore[attr-defined]


def test_a_linkedin_row_with_an_employer_url_keeps_its_lead_priority(tmp_path: Path) -> None:
    """The measurement behind the demotion is about the LinkedIn job-view PAGE. A `linkedin` row
    whose URL is an employer's (149 of 17,408 open on 2026-10-27, 24 of them Workday, which the
    CXS probe can close) is not that page, so its standing lead is asked first again."""
    engine = _store(tmp_path)
    _posting(engine, _company(engine, slug="acme", watched=False), pid="p-1")
    workday_row = _posting(
        engine,
        _company(engine, slug="jobapps:acme", watched=False, provider="linkedin"),
        pid="4458214586",
        url="https://acme.wd5.myworkdayjobs.com/Acme_Careers/job/Austin-TX/Engineer_R123",
    )
    _deliver_lead(engine, workday_row)

    url = _url_prober_that_records(_alive)
    _sweep(engine, url, budget=1)

    assert url.asked == [workday_row]  # type: ignore[attr-defined]


def test_a_linkedin_lead_is_asked_before_a_row_nobody_holds(tmp_path: Path) -> None:
    """With the guest probe on, a LinkedIn row can close (D-653), so a LinkedIn row HOLDING a lead
    takes the lead priority like any other. At a budget of one it is asked before an unheld row on
    another host."""
    engine = _store(tmp_path)
    _posting(engine, _company(engine, slug="acme", watched=False), pid="p-1")
    linkedin_row = _posting(
        engine,
        _company(engine, slug="jobapps:acme", watched=False, provider="linkedin"),
        pid="4458214586",
        url="https://www.linkedin.com/jobs/view/4458214586",
    )
    _deliver_lead(engine, linkedin_row)

    url = _url_prober_that_records(_alive)
    _sweep(engine, url, budget=1, linkedin_can_close=True)

    assert url.asked == [linkedin_row]  # type: ignore[attr-defined]


def test_a_linkedin_row_is_still_probed_when_budget_is_left(tmp_path: Path) -> None:
    """With room for both, the LinkedIn row is asked too, so a real `gone` from it can strike."""
    engine = _store(tmp_path)
    other = _posting(engine, _company(engine, slug="acme", watched=False), pid="p-1")
    linkedin_row = _posting(
        engine,
        _company(engine, slug="acme-corp", watched=False, provider="linkedin"),
        pid="4458214586",
        url="https://www.linkedin.com/jobs/view/4458214586",
    )

    url = _url_prober_that_records(_gone)
    _sweep(engine, url, budget=2)

    assert url.asked == [other, linkedin_row]  # type: ignore[attr-defined]
    assert _row(engine, linkedin_row)[1] == 1


def test_a_company_holding_a_standing_lead_is_asked_before_an_older_one(tmp_path: Path) -> None:
    """The listing path, where the probe unit is the COMPANY: a company with ANY standing lead
    among its open rows sorts ahead of one with none. Two never-asked companies tie on both
    existing terms, so today `companies.id ASC` decides and the later-id company waits."""
    engine = _store(tmp_path)
    plain = _company(engine, slug="plain", watched=False, provider="ashby")
    holder = _company(engine, slug="holder", watched=False, provider="ashby")
    _posting(engine, plain, pid="plain-1")
    lead = _posting(engine, holder, pid="holder-1")
    _deliver_lead(engine, lead)

    listing = _listing("something-else")
    report = _sweep(engine, _gone, listing_prober=listing, company_budget=1)

    assert (report.companies_due, report.companies_attempted) == (2, 1)
    assert [slug for _, _, slug in listing.asked] == ["holder"]  # type: ignore[attr-defined]


def test_the_priority_never_overrides_the_ttl(tmp_path: Path) -> None:
    """Priority reorders the DUE set; it does not widen it.

    The trap it closes is the priority becoming "always the same 300 leads": a probed row leaves
    the due set for `ttl_hours`, so the next run's budget has to flow to the rest of the class.
    Here the lead is the HIGHER id, so the first sweep proves the priority and the second proves
    the TTL still governs it — today the two probes come back in the opposite order.
    """
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    other = _posting(engine, company_id, pid="other", url="https://boards.example.test/j/other")
    lead = _posting(engine, company_id, pid="lead", url="https://boards.example.test/j/lead")
    _deliver_lead(engine, lead)

    url = _url_prober_that_records(_error)
    _sweep(engine, url, budget=1)
    second = _sweep(engine, url, budget=1)

    assert url.asked == [lead, other]  # type: ignore[attr-defined]
    # The lead is no longer due, so the whole due set is the one row that has never been asked.
    assert (second.due, second.attempted, second.budget_refused) == (1, 1, 0)


def _held_rows(engine: Engine, company_id: int, count: int) -> list[int]:
    """`count` never-asked rows, each holding its own standing lead."""
    ids = [
        _posting(engine, company_id, pid=f"held-{n}", url=f"https://boards.example.test/h/{n}")
        for n in range(count)
    ]
    for posting_id in ids:
        _deliver_lead(engine, posting_id)
    return ids


def test_a_fifth_of_the_budget_reaches_the_never_asked_tail(tmp_path: Path) -> None:
    """T284. More held rows than the budget, so the lead priority alone spends every slot on them
    and the never-asked tail is never reached (1,049 of ~1,323 probes in 36 h, measured).

    A budget of five reserves one slot. It goes to the LOWEST-id never-asked unheld row: not to
    `asked_before`, which is due again but has been answered, and not to a held row, though the
    held rows are seeded first so they hold the lowest never-asked ids.
    """
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    held = _held_rows(engine, company_id, 6)
    asked_before = _posting(
        engine, company_id, pid="asked", url="https://boards.example.test/j/asked"
    )
    with engine.begin() as conn:
        conn.execute(
            update(tables.postings)
            .where(tables.postings.c.id == asked_before)
            .values(last_death_probe_at=utcnow() - timedelta(hours=25))
        )
    tail = [
        _posting(engine, company_id, pid=f"tail-{n}", url=f"https://boards.example.test/t/{n}")
        for n in range(2)
    ]

    url = _url_prober_that_records(_error)
    report = _sweep(engine, url, budget=5)

    assert url.asked == [*held[:4], tail[0]]  # type: ignore[attr-defined]
    assert (report.due, report.attempted, report.budget_refused) == (9, 5, 4)


@pytest.mark.parametrize("linkedin_can_close", [False, True])
def test_a_linkedin_tail_row_never_takes_the_never_asked_reserve(
    tmp_path: Path, linkedin_can_close: bool
) -> None:
    """D-800. A LinkedIn job-view row no lead holds takes no reserve slot, even when the guest
    check could close it: LinkedIn's queue alone would set how long the sweep takes. The slot
    goes to the next never-asked row, though the LinkedIn one has the lower id."""
    engine = _store(tmp_path)
    _posting(
        engine,
        _company(engine, slug="jobapps:acme", watched=False, provider="linkedin"),
        pid="4458214586",
        url="https://www.linkedin.com/jobs/view/4458214586",
    )
    company_id = _company(engine, slug="acme", watched=False)
    other = _posting(engine, company_id, pid="other", url="https://boards.example.test/j/other")
    held = _held_rows(engine, company_id, 6)

    url = _url_prober_that_records(_error)
    _sweep(engine, url, budget=5, linkedin_can_close=linkedin_can_close)

    assert url.asked == [*held[:4], other]  # type: ignore[attr-defined]


@pytest.mark.parametrize("linkedin_can_close", [False, True])
def test_a_struck_linkedin_row_nobody_holds_takes_no_struck_reserve_slot(
    tmp_path: Path, linkedin_can_close: bool
) -> None:
    """D-800. Budget 4 holds one struck slot. The LinkedIn row has a strike, the older probe and
    the lower id, so only the exclusion can give the slot to the other struck row."""
    engine = _store(tmp_path)
    linkedin_row = _posting(
        engine,
        _company(engine, slug="jobapps:acme", watched=False, provider="linkedin"),
        pid="4458214586",
        url="https://www.linkedin.com/jobs/view/4458214586",
    )
    company_id = _company(engine, slug="acme", watched=False)
    other = _posting(engine, company_id, pid="other", url="https://boards.example.test/j/other")
    _held_rows(engine, company_id, 6)
    _struck(engine, linkedin_row, hours=50)
    _struck(engine, other, hours=25)

    url = _url_prober_that_records(_error)
    _sweep(engine, url, budget=4, linkedin_can_close=linkedin_can_close)

    assert other in url.asked  # type: ignore[attr-defined]
    assert linkedin_row not in url.asked  # type: ignore[attr-defined]


@pytest.mark.parametrize("last_hosts", [(), ("www.indeed.com",)])
def test_a_last_host_row_is_asked_after_every_other_due_row(
    tmp_path: Path, last_hosts: tuple[str, ...]
) -> None:
    """T344 (D-718). The Indeed row holds a standing lead and has the lowest id, so every other
    key puts it first. Listed as a last host, it goes after the unheld row on a host that can
    close, and it is still asked when the budget reaches it: the order moves, the set does not."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    indeed = _posting(engine, company_id, pid="indeed", url="https://WWW.Indeed.com/viewjob?jk=1")
    _deliver_lead(engine, indeed)
    other = _posting(engine, company_id, pid="other", url="https://boards.example.test/j/other")

    first = _url_prober_that_records(_error)
    _sweep(engine, first, budget=1, last_hosts=last_hosts)
    assert first.asked == ([other] if last_hosts else [indeed])  # type: ignore[attr-defined]

    both = _url_prober_that_records(_error)
    _age_the_probe(engine)
    _sweep(engine, both, budget=2, last_hosts=last_hosts)
    assert sorted(both.asked) == sorted([indeed, other])  # type: ignore[attr-defined]


def test_a_last_host_row_takes_no_never_asked_reserve_slot(tmp_path: Path) -> None:
    """T284's reserve goes to the lowest-id never-asked unheld row, which is the Indeed row here.
    Listed as a last host it is skipped for the next one, as a LinkedIn page row is while the
    guest check is off."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    _posting(engine, company_id, pid="indeed", url="http://www.indeed.com/viewjob?jk=1")
    other = _posting(engine, company_id, pid="other", url="https://boards.example.test/j/other")
    held = _held_rows(engine, company_id, 6)

    url = _url_prober_that_records(_error)
    _sweep(engine, url, budget=5, last_hosts=("www.indeed.com",))

    assert url.asked == [*held[:4], other]  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "listed_url",
    [
        "https://www.indeed.com/viewjob?jk=2",
        "https://www.indeed.com:443/viewjob?jk=2",
        "https://www.indeed.com#jk=2",
        "https://www.indeed.com?jk=2",
    ],
)
def test_a_last_host_matches_the_host_and_nothing_that_only_starts_with_it(
    tmp_path: Path, listed_url: str
) -> None:
    """The host's own boundary (path, port, fragment, query), as `host_key` names the host: a
    longer host sharing its prefix is an ordinary row."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    # The listed row has the lower id, so only the host test can put the lookalike first.
    _posting(engine, company_id, pid="listed", url=listed_url)
    lookalike = _posting(
        engine, company_id, pid="lookalike", url="https://www.indeed.com.example.test/j/1"
    )

    url = _url_prober_that_records(_error)
    _sweep(engine, url, budget=1, last_hosts=("www.indeed.com",))

    assert url.asked == [lookalike]  # type: ignore[attr-defined]


def test_a_listing_row_asked_within_the_ttl_is_neither_struck_nor_stamped(
    tmp_path: Path,
) -> None:
    """The listing path's per-row TTL, which the URL path has always had.

    A COMPANY is due when ANY of its open rows is never-asked or past the TTL, and every open
    row of an asked company was then struck and stamped. So one new lane row re-asks the board
    inside the TTL and an OLDER row that struck an hour ago takes its SECOND strike in the same
    day — two strikes in two runs, but not 24 h apart, which is weaker than the bar
    `CLOSE_AFTER_MISSES` is meant to set and weaker than the URL half enforces for the same
    evidence.

    `struck` was answered about an hour ago; `fresh` has never been asked. The listing omits
    both. Only `fresh` may earn a strike, and `struck`'s own timestamp must not move — moving it
    would slide the row's next legitimate ask a further TTL into the future every run.
    """
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False, provider="ashby")
    struck = _posting(engine, company_id, pid="struck")

    _sweep(engine, _gone, listing_prober=_listing("something-else"))
    assert _row(engine, struck) == ("open", 1, None)
    _set_probe_age(engine, company_id, hours=1)
    stamped_at = _last_probe(engine, struck)
    fresh = _posting(engine, company_id, pid="fresh")

    report = _sweep(engine, _gone, listing_prober=_listing("something-else"))

    assert _row(engine, struck) == ("open", 1, None)
    assert _last_probe(engine, struck) == stamped_at
    assert _row(engine, fresh) == ("open", 1, None)
    # The board DID answer about both rows and listed neither, so both are counted absent. The
    # per-row TTL withholds the strike, not the observation.
    assert (report.listing_absent, report.closed_by_listing) == (2, 0)


def test_guest_counts_reconcile_and_ignore_other_unknowns(tmp_path: Path) -> None:
    from boardwatch.core.liveness import LinkedInGuestObservation  # noqa: PLC0415
    from boardwatch.reports.run_funnel import death_probe_to_dict  # noqa: PLC0415

    engine = _store(tmp_path)
    company = _company(engine, slug="guest-counts", watched=False)
    ids = [_posting(engine, company, pid=str(i)) for i in range(7)]
    observations = dict(zip(ids[:4], [200, 404, 503, None], strict=True))

    def probe(posting_id: int, url: str) -> Liveness:
        if posting_id == ids[4]:
            return Liveness(posting_id, "alive", "refetch_ok", "HTTP 200",
                            linkedin_guest=LinkedInGuestObservation(200))
        if posting_id == ids[5]:
            return Liveness(posting_id, "dead", "linkedin_closed", "closed card",
                            linkedin_guest=LinkedInGuestObservation(200))
        if posting_id not in observations:
            return _error(posting_id, url)
        return Liveness(posting_id, "unknown", "refetch_error", "HTTP 404",
                        linkedin_guest=LinkedInGuestObservation(observations[posting_id]))

    report = _sweep(engine, probe, linkedin_can_close=True)
    block = death_probe_to_dict(report)["linkedin_guest"]
    assert block == {"attempted": 6, "http_200": 3, "http_404": 1,
                     "other_non_200": 1, "no_response": 1}
    assert sum(block[key] for key in ("http_200", "http_404", "other_non_200", "no_response")) == block["attempted"]


def test_missing_guest_measurement_serializes_null(tmp_path: Path) -> None:
    from boardwatch.reports.run_funnel import death_probe_to_dict  # noqa: PLC0415

    engine = _store(tmp_path)
    _posting(engine, _company(engine, slug="no-guest", watched=False))
    assert death_probe_to_dict(_sweep(engine, _error))["linkedin_guest"] is None
    assert death_probe_to_dict(None)["linkedin_guest"] is None


def test_over_cap_guest_response_counts_as_other_non_200(tmp_path: Path) -> None:
    import httpx  # noqa: PLC0415
    import respx  # noqa: PLC0415

    from boardwatch.core.settings import Settings  # noqa: PLC0415
    from boardwatch.pipeline.liveness import build_prober  # noqa: PLC0415
    from boardwatch.reports.run_funnel import death_probe_to_dict  # noqa: PLC0415

    engine = _store(tmp_path)
    company = _company(engine, slug="guest-cap", watched=False, provider="linkedin")
    _posting(engine, company, pid="guest", url="https://www.linkedin.com/jobs/view/4458214586")
    settings = Settings(data_dir=tmp_path, config_dir=tmp_path, lanes_enabled=("linkedin",))
    with respx.mock:
        respx.get("https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4458214586").mock(
            return_value=httpx.Response(429, headers={"Retry-After": "3600"})
        )
        report = _sweep(engine, build_prober(settings), linkedin_can_close=True)
    block = death_probe_to_dict(report)["linkedin_guest"]
    assert block["other_non_200"] == 1
    assert block["no_response"] == 0
    assert report.unknown == 1


# --- T344: what each host and kind of probe cost -----------------------------------------


def test_the_sweep_times_each_probe_and_files_it_under_its_kind_and_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T344. Seconds come from a fake clock the probers advance, so each (kind, host) row must
    hold exactly its own probes' time; asked and closed are checked against the probers' own
    call logs and the store, not against the tally that produced them."""
    from boardwatch.core.liveness import LinkedInGuestObservation
    from boardwatch.pipeline import death_probe, liveness

    clock = [100.0]
    # The sweep times the listing half; `ask_side_by_side` times each posting's probe.
    monkeypatch.setattr(death_probe, "monotonic", lambda: clock[0])
    monkeypatch.setattr(liveness, "monotonic", lambda: clock[0])
    cost_of = {"a.example": 2.0, "b.example": 0.5, "www.linkedin.com": 3.0}
    asked_hosts: list[str] = []

    def prober(posting_id: int, url: str) -> Liveness:
        host = url.split("/")[2]
        asked_hosts.append(host)
        clock[0] += cost_of[host]
        if host == "www.linkedin.com":
            return Liveness(
                posting_id=posting_id, verdict="unknown", signal="refetch_error",
                detail="HTTP 429", linkedin_guest=LinkedInGuestObservation(status_code=429),
            )
        return (_gone if host == "a.example" else _alive)(posting_id, url)

    def listing(company_id: int, provider: str, slug: str) -> Listing:
        clock[0] += 7.0
        return Listing(company_id, frozenset({"kept"}), "1 listed")

    engine = _store(tmp_path)
    lane = _company(engine, slug="lane", watched=False)
    a1 = _posting(engine, lane, pid="a1", url="https://a.example/j/1", death_strikes=1)
    _posting(engine, lane, pid="a2", url="https://a.example/j/2")
    _posting(engine, lane, pid="b1", url="https://b.example/j/1")
    _posting(engine, lane, pid="li", url="https://www.linkedin.com/jobs/view/1")
    ashby = _company(engine, slug="acme", watched=False, provider="ashby")
    _posting(engine, ashby, pid="kept")
    dropped = _posting(engine, ashby, pid="dropped", death_strikes=1)

    report = _sweep(engine, prober, listing_prober=listing)

    assert report.cost is not None
    rows = {(c.kind, c.host): c for c in report.cost}
    assert set(rows) == {
        ("url", "a.example"), ("url", "b.example"), ("linkedin_guest", "www.linkedin.com"),
        ("listing", "ashby"),
    }
    assert asked_hosts.count("a.example") == rows["url", "a.example"].asked == 2
    assert rows["url", "a.example"].seconds == pytest.approx(4.0)
    assert (rows["url", "a.example"].gone, rows["url", "a.example"].closed) == (2, 1)
    # D-754: what struck each host, for the mass-death alert. Mutation watched failing: no tally.
    assert rows["url", "a.example"].gone_signals == (("refetch_gone", 2),)
    assert rows["url", "b.example"].gone_signals == ()
    assert _row(engine, a1)[0] == "closed"
    assert (rows["url", "b.example"].asked, rows["url", "b.example"].alive) == (1, 1)
    assert rows["url", "b.example"].seconds == pytest.approx(0.5)
    li = rows["linkedin_guest", "www.linkedin.com"]
    assert (li.asked, li.unknown, li.seconds) == (1, 1, pytest.approx(3.0))
    # The listing half: one COMPANY asked, its rows counted absent/present, the close attributed.
    board = rows["listing", "ashby"]
    assert (board.asked, board.gone, board.alive, board.closed) == (1, 1, 1, 1)
    assert board.seconds == pytest.approx(7.0)
    assert _row(engine, dropped)[0] == "closed"
    assert sum(c.asked for c in report.cost if c.kind != "listing") == report.attempted
    assert sum(c.closed for c in report.cost) == report.closed


@pytest.mark.parametrize("url", ["https://xn--.example/jobs/1", "http://a:xx/jobs/1"])
def test_a_url_httpx_cannot_parse_is_costed_under_one_row_and_never_ends_the_sweep(
    tmp_path: Path, url: str
) -> None:
    """T344 review: `host_key` raises on these (IDNA, port), while the prober answers them
    `unknown`. The sweep must go on to the next row and record both."""
    engine = _store(tmp_path)
    lane = _company(engine, slug="lane", watched=False)
    _posting(engine, lane, pid="bad", url=url)
    _posting(engine, lane, pid="ok", url="https://b.example/j/1")

    report = _sweep(engine, _error)

    assert report.attempted == 2 and report.unknown == 2
    assert report.cost is not None
    assert {(c.host, c.asked) for c in report.cost} == {("(invalid url)", 1), ("b.example", 1)}


def _cost(host: str, asked: int, gone: int, *, kind: str = "url",
          signals: tuple[tuple[str, int], ...] = ()) -> DeathProbeCost:
    return DeathProbeCost(kind=kind, host=host, asked=asked, seconds=0.0, gone=gone,
                          alive=asked - gone, unknown=0, closed=0, gone_signals=signals)


@pytest.mark.parametrize(
    ("asked", "gone", "kind", "alerts"),
    [
        (20, 18, "url", True),  # exactly the ruled floor: 20 asked, 90% gone
        (20, 17, "url", False),  # 85%
        (19, 19, "url", False),  # every row gone, one short of the floor
        (20, 20, "linkedin_guest", True),
        (30, 30, "listing", False),  # `asked` counts companies there
    ],
)
def test_the_mass_death_alert_trips_at_twenty_asked_and_ninety_percent_gone(
    asked: int, gone: int, kind: str, alerts: bool
) -> None:
    """D-754, the owner's ruling: alert only, on a host with at least 20 postings asked and at
    least 90% of them gone. Mutations watched failing: `>` for either `>=`; `listing` counted."""
    from boardwatch.pipeline.death_probe import mass_death_alert

    assert (mass_death_alert([_cost("h.example", asked, gone, kind=kind)]) is not None) is alerts


def test_the_mass_death_alert_names_each_host_and_what_struck_it() -> None:
    from boardwatch.pipeline.death_probe import mass_death_alert

    alert = mass_death_alert([
        _cost("quiet.example", 40, 2),
        _cost("jobs.apple.com", 25, 25, signals=(("apple_unposted", 24), ("refetch_gone", 1))),
        _cost("careers.saic.com", 30, 30, signals=(("page_marked_closed", 30),)),
    ])

    assert alert is not None
    assert "careers.saic.com 30 of 30 (page_marked_closed 30); " in alert
    assert "jobs.apple.com 25 of 25 (apple_unposted 24, refetch_gone 1)" in alert
    assert alert.index("careers.saic.com") < alert.index("jobs.apple.com")
    assert "quiet.example" not in alert
    assert mass_death_alert([]) is None


# --- D-800: the order of the sweep, Indeed's ads by key, and hosts side by side ------------------


def test_the_apply_list_is_asked_first_then_the_leads_set_aside_then_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The queue's reader is stubbed: what it puts in each set is pinned in
    `test_delivery_queries.py`; this is the order the sweep asks in."""
    from boardwatch.pipeline import death_probe  # noqa: PLC0415

    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    unheld, aside, listed = [
        _posting(engine, company_id, pid=f"p-{n}", url=f"https://boards.example.test/j/{n}")
        for n in range(3)
    ]
    monkeypatch.setattr(
        death_probe,
        "leads_in_view",
        lambda conn: ({_job_id(engine, listed)}, {_job_id(engine, aside)}),
    )

    url = _url_prober_that_records(_error)
    _sweep(engine, url, budget=3)

    assert url.asked == [listed, aside, unheld]  # type: ignore[attr-defined]


def test_a_skipped_job_gets_no_priority(tmp_path: Path) -> None:
    """The skipped lead was never asked and has the lower id; the lead on the list was asked two
    days ago. With one place, the lead on the list takes it."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    skipped = _posting(engine, company_id, pid="skipped", url="https://boards.example.test/j/1")
    listed = _posting(engine, company_id, pid="listed", url="https://boards.example.test/j/2")
    _deliver_lead(engine, skipped)
    _deliver_lead(engine, listed)
    with engine.begin() as conn:
        conn.execute(
            update(tables.postings)
            .where(tables.postings.c.id == listed)
            .values(last_death_probe_at=utcnow() - timedelta(hours=48))
        )
    with engine.begin() as conn:
        mark_job_skipped(conn, job_id=_job_id(engine, skipped), at=utcnow())

    url = _url_prober_that_records(_error)
    _sweep(engine, url, budget=1)

    assert url.asked == [listed]  # type: ignore[attr-defined]


def _key(n: int) -> str:
    return f"{n:016x}"


def _ad(engine: Engine, company_id: int, n: int, *, death_strikes: int = 0) -> int:
    return _posting(
        engine,
        company_id,
        pid=f"ad-{n}",
        url=f"https://www.indeed.com/viewjob?jk={_key(n)}",
        death_strikes=death_strikes,
    )


def _indeed(answer: dict[str, bool]):  # type: ignore[no-untyped-def]
    requests: list[list[str]] = []

    def ask(keys):  # type: ignore[no-untyped-def]
        requests.append(list(keys))
        return answer

    ask.requests = requests  # type: ignore[attr-defined]
    return ask


def test_an_expired_indeed_ad_closes_on_its_second_day(tmp_path: Path) -> None:
    engine = _store(tmp_path)
    posting_id = _ad(engine, _company(engine, slug="acme", watched=False), 1)
    indeed = _indeed({_key(1): True})
    url = _url_prober_that_records(_alive)

    first = _sweep(engine, url, indeed_prober=indeed)
    assert (first.gone, first.closed) == (1, 0)
    assert _row(engine, posting_id) == ("open", 1, None)
    _age_the_probe(engine)
    second = _sweep(engine, url, indeed_prober=indeed)

    assert (second.closed, second.closed_by_url) == (1, 1)
    assert _row(engine, posting_id)[:2] == ("closed", 2)
    assert _events(engine, posting_id) == ["closed"]
    assert indeed.requests == [[_key(1)], [_key(1)]]  # type: ignore[attr-defined]
    assert url.asked == []  # type: ignore[attr-defined]


def test_indeeds_answer_clears_strikes_and_counts_a_dropped_ad(tmp_path: Path) -> None:
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    still_open = _ad(engine, company_id, 1, death_strikes=1)
    dropped = _ad(engine, company_id, 2)

    report = _sweep(
        engine, _url_prober_that_records(_error), indeed_prober=_indeed({_key(1): False})
    )

    assert _row(engine, still_open)[:2] == ("open", 0)
    assert _row(engine, dropped)[:2] == ("open", 1)
    assert (report.due, report.attempted, report.budget_refused) == (2, 2, 0)
    assert (report.gone, report.alive, report.unknown, report.strikes_cleared) == (1, 1, 0, 1)
    assert report.cost is not None
    assert [(c.kind, c.asked, c.gone, c.alive) for c in report.cost] == [("indeed", 2, 1, 1)]


@pytest.mark.parametrize("fault", ["empty", "raises"])
def test_an_indeed_fault_strikes_nothing(tmp_path: Path, fault: str) -> None:
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    ids = [_ad(engine, company_id, 1, death_strikes=1), _ad(engine, company_id, 2)]

    def ask(keys):  # type: ignore[no-untyped-def]
        if fault == "raises":
            raise RuntimeError("blocked")
        return {}

    report = _sweep(engine, _url_prober_that_records(_gone), indeed_prober=ask)

    assert [_row(engine, i)[:2] for i in ids] == [("open", 1), ("open", 0)]
    assert (report.gone, report.unknown, report.closed) == (0, 2, 0)


def test_an_ad_with_an_employer_page_is_asked_there_and_never_by_key(tmp_path: Path) -> None:
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    resolved = _ad(engine, company_id, 1)
    plain = _ad(engine, company_id, 2)
    with engine.begin() as conn:
        record_application_destination(
            conn,
            posting_id=resolved,
            url="https://careers.example.test/jobs/1",
            source_url=f"https://www.indeed.com/viewjob?jk={_key(1)}",
            evidence_ref="ledger.json#1",
            verified_at=utcnow(),
        )
    indeed = _indeed({_key(2): False})
    asked: list[tuple[int, str]] = []

    def prober(posting_id: int, url: str) -> Liveness:
        asked.append((posting_id, url))
        return _alive(posting_id, url)

    report = _sweep(engine, prober, indeed_prober=indeed)

    assert asked == [(resolved, "https://careers.example.test/jobs/1")]
    assert indeed.requests == [[_key(2)]]  # type: ignore[attr-defined]
    assert _row(engine, plain)[:2] == ("open", 0)
    assert (report.due, report.attempted) == (2, 2)


def test_without_an_indeed_prober_an_ad_is_asked_as_a_page(tmp_path: Path) -> None:
    engine = _store(tmp_path)
    posting_id = _ad(engine, _company(engine, slug="acme", watched=False), 1)

    url = _url_prober_that_records(_alive)
    report = _sweep(engine, url)

    assert url.asked == [posting_id]  # type: ignore[attr-defined]
    assert report.cost is not None
    assert [c.kind for c in report.cost] == ["url"]


def test_one_night_asks_indeed_at_most_thirteen_times_about_a_hundred_ads(
    tmp_path: Path,
) -> None:
    """1,301 ads due: 13 requests of 100 keys (the shortlist's own check needs the other two of the
    15 approved for a night), and the one left over is reported refused. The URL
    budget of zero shows the ads are outside it."""
    engine = _store(tmp_path)
    company_id = _company(engine, slug="acme", watched=False)
    now = utcnow()
    with engine.begin() as conn:
        for n in range(1301):
            job_id = conn.execute(
                insert(tables.jobs).values(created_at=now)
            ).inserted_primary_key[0]
            insert_posting(
                conn, company_id=company_id, job_id=job_id, provider_posting_id=f"ad-{n}",
                title="Engineer", normalized_title="engineer",
                url=f"https://www.indeed.com/viewjob?jk={_key(n)}", locations_json=["Remote"],
                remote_policy="remote", first_seen_at=now, last_seen_at=now, status="open",
                consecutive_missing=0, content_hash=content_hash(BODY), body_text=BODY,
            )
    indeed = _indeed({_key(n): False for n in range(1301)})

    report = _sweep(engine, _error, budget=0, indeed_prober=indeed)

    assert [len(keys) for keys in indeed.requests] == [100] * 13  # type: ignore[attr-defined]
    assert (report.due, report.attempted, report.budget_refused) == (1301, 1300, 1)


def test_four_workers_give_the_result_one_worker_gives(tmp_path: Path) -> None:
    def outcome(workers: int) -> tuple[object, ...]:
        engine = _store(tmp_path / str(workers))
        company_id = _company(engine, slug="acme", watched=False)
        ids = [
            _posting(
                engine,
                company_id,
                pid=f"p-{n}",
                url=f"https://{'abc'[n % 3]}.example.test/j/{n}",
                death_strikes=n % 2,
            )
            for n in range(12)
        ]

        def prober(posting_id: int, url: str) -> Liveness:
            n = int(url.rsplit("/", 1)[1])
            return [_gone, _alive, _error, _gone][n % 4](posting_id, url)

        report = _sweep(engine, prober, budget=12, workers=workers)
        assert report.cost is not None
        return (
            (report.due, report.attempted, report.gone, report.alive, report.unknown,
             report.closed, report.strikes_cleared),
            [_row(engine, i)[:2] for i in ids],
            sorted((c.host, c.asked, c.gone, c.closed) for c in report.cost),
        )

    one = outcome(1)
    four = outcome(4)

    assert four == one
    assert one[0] == (12, 12, 6, 3, 3, 3, 3)
