"""T511: a run fills the places its ranked leads lose from the cleared jobs waiting below the cutoff.

The world in every test: run 1 ranks and judges every seeded job (`gate.depth` is the whole
store) and delivers only the newest, so the rest wait, each with a current `eligible`, in-band
reading. Run 2 ranks a shallow `depth` of four and fills four places. `ids` is in the order the
jobs were posted, newest first, which is their rank order: every other scoring input is the same.
Expected values are read off those facts and the pages each test declares dead, never off the
code under test.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from sqlalchemy import select, update

from boardwatch.core.clock import utcnow
from boardwatch.core.liveness import Liveness
from boardwatch.core.settings import load_settings
from boardwatch.eligibility.facts import Facts
from boardwatch.pipeline import runner
from boardwatch.pipeline.runner import PipelineSummary, run_pipeline
from boardwatch.store import tables
from boardwatch.store.db import get_engine
from tests.pipeline.test_gate_stage import (
    BODY,
    _arm_gate_with_depth,
    _dispositions,
    _entry_band,
    _job_of,
    _needs_an_executable_fake,
    _ready,
    _seed,
    env,
    fake_claude,
)
from tests.pipeline.test_live_text import REFUSED

__all__ = ["env", "fake_claude"]  # the fixtures, imported so pytest resolves them here

LIMIT = "Please note we accept only one application per candidate. "


def _run(data_dir: Path, apps: Path, *, top_n: int, **kwargs: Any) -> PipelineSummary:
    settings = load_settings(data_dir=data_dir)
    summary = run_pipeline(
        get_engine(data_dir), settings, console=Console(quiet=True), out_root=apps,
        resume_path=settings.config_dir / "resume.yaml", skip_scan=True, top_n=top_n, **kwargs,
    )
    assert summary.fatal is None, summary.errors
    return summary


def _arm(data_dir: Path, *, depth: int) -> None:
    """The gate with the seniority hold on: only then does the ranker know which cleared jobs wait."""
    _arm_gate_with_depth(data_dir, depth=depth)
    config = load_settings(data_dir=data_dir).config_dir / "config.toml"
    config.write_text(config.read_text() + "seniority_hold = true\n", encoding="utf-8")


def _waiting_world(
    data_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    n: int,
    *,
    urls: Mapping[int, str] | None = None,
    bodies: Mapping[int, str] | None = None,
    before: Callable[[], None] | None = None,
) -> list[int]:
    """`n` jobs, run 1 done: `ids[0]` is built, `ids[1:]` wait with a current reading."""
    _ready(data_dir)
    ids = [
        _seed(data_dir, slug=f"acme-fill-{i}", body=(bodies or {}).get(i, BODY))
        for i in range(n)
    ]
    for i, pid in enumerate(ids):
        values: dict[str, Any] = {"posted_at": utcnow() - timedelta(days=i + 1)}
        if urls and i in urls:
            values["url"] = urls[i]
        # A company each: one employer's application limit is counted by company name.
        with get_engine(data_dir).begin() as conn:
            conn.execute(
                update(tables.postings).where(tables.postings.c.id == pid).values(**values)
            )
            conn.execute(
                update(tables.companies)
                .where(tables.companies.c.slug == f"acme-fill-{i}")
                .values(name=f"Acme {i}")
            )
    _arm(data_dir, depth=n)
    _entry_band(data_dir)
    if before is not None:
        before()
    monkeypatch.setenv("GATE_FAKE_MODE", "ok")
    monkeypatch.setenv("GATE_FAKE_SENIORITY", "yes")
    first = _run(data_dir, tmp_path / "apps1", top_n=1)
    assert [lead.posting_id for lead in first.tailored] == [ids[0]]
    assert first.gate_judged == n
    _arm(data_dir, depth=4)
    return ids


class _Pages:
    """A prober that answers from declared ids and records what it was asked."""

    def __init__(self, dead: Iterable[int] = (), unknown: Iterable[int] = ()) -> None:
        self.dead = frozenset(dead)
        self.unknown = frozenset(unknown)
        self.asked: list[int] = []

    def __call__(self, posting_id: int, url: str) -> Liveness:
        self.asked.append(posting_id)
        if posting_id in self.dead:
            return Liveness(posting_id, "dead", "refetch_gone", "HTTP 404")
        if posting_id in self.unknown:
            return Liveness(posting_id, "unknown", "refetch_error", "timeout")
        return Liveness(posting_id, "alive", "refetch_ok", "HTTP 200")


def _delivered(summary: PipelineSummary) -> list[int]:
    return [lead.posting_id for lead in summary.tailored]


def _artifact(apps: Path, pattern: str) -> dict[str, Any]:
    (path,) = apps.glob(f"*/{pattern}")
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _waiting_file(apps: Path) -> list[int]:
    ids: list[int] = _artifact(apps, "waiting-*.json")["posting_ids"]
    return ids


def _funnel(summary: PipelineSummary) -> dict[str, Any]:
    assert summary.funnel is not None
    loaded: dict[str, Any] = json.loads(summary.funnel.json_path.read_text(encoding="utf-8"))
    return loaded


@_needs_an_executable_fake
def test_dead_ranked_leads_are_replaced_from_the_waiting_jobs_and_the_surplus_waits(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ten jobs. Run 2 ranks ids 1-4 and two are dead. Ids 5-9 wait below the cutoff: the two
    best fill the places, the other three are live and surplus."""
    direct = "https://jobs.ashbyhq.com/acme/00000000-0000-0000-0000-{:012d}"
    ids = _waiting_world(
        # Direct at every even place, so the share's reorder leaves the rank order as it is.
        env, tmp_path, monkeypatch, 10, urls={i: direct.format(i) for i in (0, 2, 4, 6, 8)}
    )
    config_dir = load_settings(data_dir=env).config_dir
    (config_dir / "apply-routes.toml").write_text('auto_hosts = ["ashbyhq.com"]\n', "utf-8")
    config = config_dir / "config.toml"
    config.write_text("slate_direct_share = 0.5\n" + config.read_text(), encoding="utf-8")
    pages = _Pages(dead=ids[1:3])

    summary = _run(env, tmp_path / "apps2", top_n=4, liveness_prober=pages)

    assert _delivered(summary) == [ids[3], ids[4], ids[5], ids[6]]
    assert summary.gate_judged == 0, "a refill spends no judge call"
    assert sorted(pages.asked) == sorted(ids[1:])
    assert sorted(_waiting_file(tmp_path / "apps2")) == sorted(ids[7:])
    ledger = _dispositions(env)
    jobs = _job_of(env, ids)
    assert [ledger.get(jobs[p]) for p in ids[3:7]] == ["built"] * 4
    assert [ledger.get(jobs[p]) for p in [*ids[1:3], *ids[7:]]] == [None] * 5

    funnel = _funnel(summary)
    assert funnel["reconciles"] is True
    assert funnel["direct_share"]["state"] == "measured"
    assert funnel["direct_share"]["reconciles"] is True
    checks = [c for c in funnel["cross_checks"] if c["name"].startswith("direct_share:")]
    assert checks and [c["name"] for c in checks if not c["agrees"]] == []
    cut = _artifact(tmp_path / "apps2", "slate-cut-*.json")
    assert cut["refill"] == {
        "open_places": 2, "asked": 5, "taken": 5, "gone": 0, "unknown": 0,
    }


@_needs_an_executable_fake
def test_the_refill_asks_again_until_the_places_are_full(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two places open, so six are asked, five of them dead. One place is still open, so three
    more are asked. Ids 14 and 15 are never asked."""
    ids = _waiting_world(env, tmp_path, monkeypatch, 16)
    pages = _Pages(dead=[*ids[1:3], *ids[5:10]])

    summary = _run(env, tmp_path / "apps2", top_n=4, liveness_prober=pages)

    assert _delivered(summary) == [ids[3], ids[4], ids[10], ids[11]]
    assert sorted(pages.asked) == sorted(ids[1:14])
    assert (summary.liveness_checked, summary.liveness_dead) == (13, 7)
    assert sorted(_waiting_file(tmp_path / "apps2")) == sorted(ids[12:])
    assert _funnel(summary)["reconciles"] is True


@_needs_an_executable_fake
def test_the_refill_stops_when_no_waiting_job_is_left(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _waiting_world(env, tmp_path, monkeypatch, 14)
    pages = _Pages(dead=[*ids[1:3], *ids[5:]])

    summary = _run(env, tmp_path / "apps2", top_n=4, liveness_prober=pages)

    assert _delivered(summary) == [ids[3], ids[4]]
    assert sorted(pages.asked) == sorted(ids[1:])
    assert _waiting_file(tmp_path / "apps2") == []
    assert _funnel(summary)["reconciles"] is True


@_needs_an_executable_fake
def test_an_unknown_waiting_job_keeps_waiting_and_a_dead_one_is_struck(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One place open. Id 5 does not answer, id 6 is dead, id 7 takes the place. Id 6 is on an
    unwatched board, so the run's own probe is what strikes it: the sweep is kept out."""
    ids = _waiting_world(env, tmp_path, monkeypatch, 8)
    with get_engine(env).begin() as conn:
        conn.execute(
            update(tables.companies)
            .where(tables.companies.c.slug == "acme-fill-6")
            .values(watched=False, provider="linkedin")
        )

    def no_sweep(*args: object, **kwargs: object) -> None:
        raise RuntimeError("no sweep in this test")

    monkeypatch.setattr(runner, "sweep_unwatched_deaths", no_sweep)
    pages = _Pages(dead=[ids[1], ids[6]], unknown=[ids[5]])

    summary = _run(env, tmp_path / "apps2", top_n=4, liveness_prober=pages)

    assert _delivered(summary) == [ids[2], ids[3], ids[4], ids[7]]
    assert _job_of(env, ids)[ids[5]] not in _dispositions(env)
    assert _waiting_file(tmp_path / "apps2") == [ids[5]]
    assert summary.liveness_struck == 1
    with get_engine(env).connect() as conn:
        strikes = conn.execute(
            select(tables.postings.c.death_strikes).where(tables.postings.c.id == ids[6])
        ).scalar_one()
    assert strikes == 1
    assert _artifact(tmp_path / "apps2", "slate-cut-*.json")["refill"] == {
        "open_places": 1, "asked": 3, "taken": 1, "gone": 1, "unknown": 1,
    }


@_needs_an_executable_fake
def test_a_refilled_lead_whose_resume_fails_is_recorded_seen(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It builds no résumé, so only the `seen` row says it was presented."""
    ids = _waiting_world(env, tmp_path, monkeypatch, 6)
    real = runner.run_tailor

    def tailor(engine: Any, settings: Any, posting_id: int, **kwargs: Any) -> Any:
        if posting_id == ids[5]:
            raise RuntimeError("tailor failed")
        return real(engine, settings, posting_id, **kwargs)

    monkeypatch.setattr(runner, "run_tailor", tailor)

    summary = _run(env, tmp_path / "apps2", top_n=4, liveness_prober=_Pages(dead=[ids[1]]))

    assert summary.tailor_failed_ids == [ids[5]]
    assert _dispositions(env)[_job_of(env, ids)[ids[5]]] == "seen"


@_needs_an_executable_fake
def test_nothing_past_the_cutoff_is_asked_when_the_ranked_leads_fill_every_place(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _waiting_world(env, tmp_path, monkeypatch, 8)
    pages = _Pages()

    summary = _run(env, tmp_path / "apps2", top_n=4, liveness_prober=pages)

    assert _delivered(summary) == ids[1:5]
    assert sorted(pages.asked) == sorted(ids[1:5])
    assert sorted(_waiting_file(tmp_path / "apps2")) == sorted(ids[5:])


@_needs_an_executable_fake
def test_a_waiting_job_over_its_employers_limit_is_neither_asked_nor_delivered(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ids 5 and 6 allow one application each. In run 1 they are two companies; by run 2 they are
    one employer, so id 6 is over the limit id 5 takes."""
    ids = _waiting_world(
        env, tmp_path, monkeypatch, 8, bodies={5: LIMIT + BODY, 6: LIMIT + BODY}
    )
    with get_engine(env).begin() as conn:
        conn.execute(
            update(tables.companies)
            .where(tables.companies.c.slug.in_(["acme-fill-5", "acme-fill-6"]))
            .values(name="Capco")
        )
    pages = _Pages(dead=ids[1:3])

    summary = _run(env, tmp_path / "apps2", top_n=4, liveness_prober=pages)

    assert _delivered(summary) == [ids[3], ids[4], ids[5], ids[7]]
    assert ids[6] not in pages.asked
    assert ids[6] not in _waiting_file(tmp_path / "apps2")


@_needs_an_executable_fake
def test_the_main_check_and_every_round_share_two_indeed_requests(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One ranked ad takes the first request and the first refill round the second. The next
    round's ads are answered `unknown` with no request and no page."""
    ads = [1, *range(5, 15)]
    ids = _waiting_world(
        env, tmp_path, monkeypatch, 15,
        urls={i: f"https://www.indeed.com/viewjob?jk={i:016x}" for i in ads},
    )
    requests: list[Sequence[str]] = []

    def indeed(keys: Sequence[str]) -> Mapping[str, bool | None]:
        requests.append(keys)
        # Every ad asked about has expired; one live stranger keeps the answer from reading as
        # silence, which is `unknown`.
        return {**{key: True for key in keys}, "f" * 16: False}

    pages = _Pages(dead=[ids[2]])

    summary = _run(
        env, tmp_path / "apps2", top_n=4, liveness_prober=pages, indeed_prober=indeed
    )

    assert [len(keys) for keys in requests] == [1, 6]
    assert not set(pages.asked) & {ids[i] for i in ads}
    assert _delivered(summary) == [ids[3], ids[4]]
    assert sorted(_waiting_file(tmp_path / "apps2")) == sorted(ids[11:])


@_needs_an_executable_fake
def test_a_fresh_pass_does_not_refill(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _waiting_world(env, tmp_path, monkeypatch, 8)
    pages = _Pages(dead=ids[1:3])

    summary = _run(
        env, tmp_path / "apps2", top_n=4, liveness_prober=pages, fresh_hours=24
    )

    assert _delivered(summary) == [ids[3], ids[4]]
    assert sorted(pages.asked) == sorted(ids[1:5])
    assert _artifact(tmp_path / "apps2", "slate-cut-*.json")["refill"] is None


@_needs_an_executable_fake
def test_a_run_with_no_prober_does_not_refill(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _waiting_world(env, tmp_path, monkeypatch, 8)

    summary = _run(env, tmp_path / "apps2", top_n=4)

    assert _delivered(summary) == ids[1:5]
    assert _artifact(tmp_path / "apps2", "slate-cut-*.json")["refill"] is None


@_needs_an_executable_fake
def test_a_fault_in_a_refill_batch_costs_the_rest_of_the_refill_only(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first batch (ids 5-10) settles and one of it takes a place. The prober raises on the
    second (ids 11-13), so ids 11-15 keep waiting and the run delivers what it has."""
    ids = _waiting_world(env, tmp_path, monkeypatch, 16)
    pages = _Pages(dead=[*ids[1:3], *ids[5:10]])

    def prober(posting_id: int, url: str) -> Liveness:
        if posting_id == ids[11]:
            raise RuntimeError("boom")
        return pages(posting_id, url)

    summary = _run(env, tmp_path / "apps2", top_n=4, liveness_prober=prober)

    assert _delivered(summary) == [ids[3], ids[4], ids[10]]
    assert (
        "refill: stopped after 6 of 11 waiting job(s) asked (RuntimeError: boom)"
        in summary.errors
    )
    assert sorted(_waiting_file(tmp_path / "apps2")) == sorted(ids[11:])
    jobs = _job_of(env, ids)
    assert [_dispositions(env).get(jobs[p]) for p in ids[11:]] == [None] * 5
    assert _funnel(summary)["reconciles"] is True
    assert _artifact(tmp_path / "apps2", "slate-cut-*.json")["refill"] == {
        "open_places": 2, "asked": 6, "taken": 1, "gone": 5, "unknown": 0,
    }


@_needs_an_executable_fake
def test_a_waiting_job_whose_live_page_is_rejected_gives_its_place_to_the_next(
    env: Path, tmp_path: Path, fake_claude: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Id 5 is on an unwatched board and its live ad asks eight years of a person with one. The
    sweep is kept out, so the refill is the first to read the page."""

    def one_year() -> None:
        with get_engine(env).begin() as conn:
            conn.execute(
                update(tables.profile).values(
                    eligibility_facts_json=Facts(total_years_experience=1).model_dump(mode="json"),
                    eligibility_policy_json={"families": {"experience_years": "blocker"}},
                )
            )

    ids = _waiting_world(env, tmp_path, monkeypatch, 8, before=one_year)
    with get_engine(env).begin() as conn:
        conn.execute(
            update(tables.companies)
            .where(tables.companies.c.slug == "acme-fill-5")
            .values(watched=False, provider="linkedin")
        )

    def no_sweep(*args: object, **kwargs: object) -> None:
        raise RuntimeError("no sweep in this test")

    monkeypatch.setattr(runner, "sweep_unwatched_deaths", no_sweep)
    pages = _Pages(dead=[ids[1]])

    def prober(posting_id: int, url: str) -> Liveness:
        if posting_id == ids[5]:
            return Liveness(posting_id, "alive", "refetch_ok", "HTTP 200", ad_html=REFUSED)
        return pages(posting_id, url)

    summary = _run(env, tmp_path / "apps2", top_n=4, liveness_prober=prober)

    assert summary.live_text_rejected_ids == [ids[5]]
    assert _delivered(summary) == [ids[2], ids[3], ids[4], ids[6]]
    assert _waiting_file(tmp_path / "apps2") == [ids[7]]
    assert _job_of(env, ids)[ids[5]] not in _dispositions(env)
    assert _funnel(summary)["reconciles"] is True


@_needs_an_executable_fake
@pytest.mark.parametrize("fresh_hours", [None, 24])
def test_waiting_jobs_are_linked_before_the_first_page_is_asked_and_not_on_a_fresh_pass(
    env: Path,
    tmp_path: Path,
    fake_claude: Path,
    monkeypatch: pytest.MonkeyPatch,
    fresh_hours: int | None,
) -> None:
    """Ids 5-7 wait. A full run hands them to both link steps before it asks about any page."""
    ids = _waiting_world(env, tmp_path, monkeypatch, 8)
    events: list[str] = []
    linked: dict[str, set[int]] = {}

    def recording(name: str, position: int) -> None:
        real = getattr(runner, name)

        def step(*args: Any, **kwargs: Any) -> Any:
            events.append(name)
            linked[name] = set(args[position])
            return real(*args, **kwargs)

        monkeypatch.setattr(runner, name, step)

    recording("_record_on_disk_links", 2)
    recording("_link_local_twins", 1)
    pages = _Pages()

    def prober(posting_id: int, url: str) -> Liveness:
        events.append("ask")
        return pages(posting_id, url)

    _run(env, tmp_path / "apps2", top_n=4, liveness_prober=prober, fresh_hours=fresh_hours)

    assert events[:3] == ["_record_on_disk_links", "_link_local_twins", "ask"]
    waiting = set(ids[5:])
    for name in ("_record_on_disk_links", "_link_local_twins"):
        assert linked[name] & waiting == (waiting if fresh_hours is None else set()), name
