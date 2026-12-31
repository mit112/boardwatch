"""D-846 through `run_pipeline`: when LinkedIn is asked, who writes, and what a run that ends early leaves.

`tests/unit/test_linkedin_head_start.py` pins what an early answer may do. The scan here is a fake that waits
for an event, so an overlap is proved by both sides being in flight at once and never by a clock.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from threading import Event, current_thread
from typing import Any

import pytest
from rich.console import Console
from sqlalchemy import Engine, event, select, update

from boardwatch.core.liveness import Liveness
from boardwatch.core.settings import Settings, load_settings
from boardwatch.pipeline import runner as runner_mod
from boardwatch.pipeline.death_probe import LinkedInHeadStart
from boardwatch.pipeline.runner import PipelineSummary, run_pipeline
from boardwatch.scan.coordinator import ScanSummary
from boardwatch.store import tables
from boardwatch.store.db import get_engine
from boardwatch.store.queries import insert_run
from tests.pipeline.test_death_probe_stage import _ready
from tests.pipeline.test_lane_stage import StubLane
from tests.unit.test_death_probe import _deliver_lead

WAIT = 20.0
CHECK_LEADS = runner_mod.check_leads
THREAD = "linkedin-head-start"


def _page(n: int) -> str:
    return f"https://www.linkedin.com/jobs/view/{4000000000 + n}"


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return tmp_path / "data"


def _jobs(data_dir: Path, count: int) -> list[int]:
    """`count` open LinkedIn jobs of unwatched companies, never asked about."""
    ids = _ready(data_dir, count, provider="linkedin")
    with get_engine(data_dir).begin() as conn:
        for n, posting_id in enumerate(ids):
            conn.execute(
                update(tables.postings)
                .where(tables.postings.c.id == posting_id).values(url=_page(n))
            )
    return ids


def _rows(data_dir: Path) -> dict[int, tuple[str, int, bool]]:
    p = tables.postings.c
    with get_engine(data_dir).connect() as conn:
        return {
            int(r.id): (str(r.status), int(r.death_strikes), r.last_death_probe_at is not None)
            for r in conn.execute(select(p.id, p.status, p.death_strikes, p.last_death_probe_at))
        }


class Prober:
    """Answers every page closed, and records on which thread each was asked. What the shortlist
    check asks later in the run is kept apart: it is a different question about the same jobs."""

    def __init__(self, *, enough: int = 1) -> None:
        self.asked: list[tuple[int, str, str]] = []
        self.by_the_shortlist: list[int] | None = None
        self.enough = Event()
        self._enough = enough
        self.on_ask: Callable[[], None] = lambda: None
        self.on_shortlist: Callable[[], None] = lambda: None

    def __call__(self, posting_id: int, url: str) -> Liveness:
        closed = Liveness(posting_id, "dead", "linkedin_closed", "linkedin guest top card closed")
        if self.by_the_shortlist is not None:
            self.by_the_shortlist.append(posting_id)
            return closed
        self.on_ask()
        self.asked.append((posting_id, url, current_thread().name))
        if len(self.asked) >= self._enough:
            self.enough.set()
        return closed

    def early(self) -> list[int]:
        return [pid for pid, _url, thread in self.asked if thread == THREAD]


def _held_at(
    page: int, prober: Prober, monkeypatch: pytest.MonkeyPatch
) -> list[LinkedInHeadStart]:
    """The head start does not get past its `page`th page until it is told to stop: how far it comes
    is decided here, and not by how fast the machine is. Returns those that were told, as they are."""
    told = Event()
    stopped: list[LinkedInHeadStart] = []
    stop = LinkedInHeadStart.stop

    def noted(self: LinkedInHeadStart) -> None:
        if self not in stopped:
            stopped.append(self)
        stop(self)
        told.set()

    def hold() -> None:
        if current_thread().name == THREAD and len(prober.asked) == page - 1:
            told.wait(WAIT)

    monkeypatch.setattr(LinkedInHeadStart, "stop", noted)
    prober.on_ask = hold
    return stopped


def _scan(until: Event | None, *, outage: bool = False) -> Callable[..., ScanSummary]:
    """A scan that lasts until `until` is set, and says in `.met` whether that happened in time."""

    def fake(
        engine: Engine, settings: Settings, *,
        on_run_started: Callable[[int], None] | None = None, **_ignored: Any,
    ) -> ScanSummary:
        run_id = insert_run(engine)
        assert on_run_started is not None
        on_run_started(run_id)
        if until is not None:
            assert until.wait(WAIT), "LinkedIn was not asked while the scan was running"
        return ScanSummary(run_id=run_id, companies=1 if outage else 0)

    return fake


def _run(
    data_dir: Path, out_root: Path, monkeypatch: pytest.MonkeyPatch, prober: Prober | None,
    scan: Callable[..., ScanSummary], *, lane: StubLane | None = None, engine: Engine | None = None,
    **overrides: object,
) -> PipelineSummary:
    def check_leads(*args: Any, **kwargs: Any) -> Any:
        if prober is not None and prober.by_the_shortlist is None:
            prober.by_the_shortlist = []
            prober.on_shortlist()
        return shortlist_check(*args, **kwargs)

    shortlist_check = CHECK_LEADS
    monkeypatch.setattr(runner_mod, "check_leads", check_leads)
    monkeypatch.setattr(runner_mod, "scan_under_lease", scan)
    factory = lambda _ctx: lane or StubLane([])  # noqa: E731
    monkeypatch.setattr(runner_mod, "LANE_FACTORIES", {"linkedin": factory, "stub": factory})
    settings = load_settings(data_dir=data_dir).model_copy(
        update={"lanes_enabled": ("linkedin",), "death_probe_budget": 50, **overrides}
    )
    return run_pipeline(
        engine or get_engine(data_dir), settings, console=Console(quiet=True), out_root=out_root,
        resume_path=settings.config_dir / "resume.yaml", top_n=5, liveness_prober=prober,
    )


def _beside_scan(out_root: Path) -> Any:
    (found,) = out_root.glob("*/funnel-*.json")
    return json.loads(found.read_text())["death_probe"]["beside_scan"]


def test_linkedin_is_asked_during_the_scan_after_the_lane_and_settled_by_the_sweep(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (job,) = _jobs(env, 1)
    lane_ended = Event()

    class Lane(StubLane):
        def collect(self, *args: Any) -> Any:
            result = super().collect(*args)
            lane_ended.set()
            return result

    prober = Prober()
    before_the_lane: list[bool] = []
    prober.on_ask = lambda: before_the_lane.append(not lane_ended.is_set())
    summary = _run(
        env, tmp_path / "apps", monkeypatch, prober, _scan(prober.enough),
        lane=Lane([], delay=0.2),
    )

    assert summary.fatal is None, summary.errors
    assert prober.asked == [(job, _page(0), THREAD)], "asked once, and beside the scan"
    assert before_the_lane == [False]
    assert prober.by_the_shortlist == [job], "the second question of this run is what must not count"
    assert _rows(env) == {job: ("open", 1, True)}, "two gone answers in one run are one strike"
    beside = _beside_scan(tmp_path / "apps")
    assert (beside["asked"], beside["taken"]) == (1, 1)


def test_the_background_thread_reads_the_store_and_never_writes_it(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _jobs(env, 3)
    engine = get_engine(env)
    said: dict[str, set[str]] = {}

    def note(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        said.setdefault(current_thread().name, set()).add(statement.split()[0].upper())

    event.listen(engine, "before_cursor_execute", note)
    prober = Prober(enough=3)
    summary = _run(
        env, tmp_path / "apps", monkeypatch, prober, _scan(prober.enough), engine=engine
    )

    assert summary.fatal is None, summary.errors
    assert prober.early() == ids
    writes = {"INSERT", "UPDATE", "DELETE", "REPLACE"}
    assert "SELECT" in said[THREAD], "the listener does not see that thread, so this proves nothing"
    assert not said[THREAD] & writes
    assert "UPDATE" in said[current_thread().name]


def test_a_run_that_ends_before_its_sweep_leaves_no_strike_no_stamp_and_stops_asking(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _jobs(env, 6)
    prober = Prober(enough=2)
    stopped = _held_at(3, prober, monkeypatch)
    summary = _run(
        env, tmp_path / "apps", monkeypatch, prober, _scan(prober.enough, outage=True)
    )

    assert summary.fatal is not None, "the fake outage did not end the run"
    (head_start,) = stopped
    assert head_start._thread is not None
    head_start._thread.join(WAIT)
    assert prober.early() == ids[:3], "two pages, the one in flight, and none after it was told"
    assert len(prober.asked) == 3
    assert set(_rows(env).values()) == {("open", 0, False)}


def test_a_run_settles_the_same_with_a_head_start_as_without(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four of the six leads' pages are answered early. Each page is asked once either way."""

    def night(name: str, *, head_start: bool) -> tuple[Any, Any, list[int]]:
        monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / name / "cfg"))
        data_dir = tmp_path / name / "data"
        ids = _jobs(data_dir, 6)
        for posting_id in ids:
            _deliver_lead(get_engine(data_dir), posting_id)
        with get_engine(data_dir).begin() as conn:
            conn.execute(
                update(tables.postings).where(tables.postings.c.id.in_(ids[::2]))
                .values(death_strikes=1)
            )
        prober = Prober(enough=3)
        _held_at(4, prober, monkeypatch)
        summary = _run(
            data_dir, tmp_path / name / "apps", monkeypatch, prober,
            _scan(prober.enough if head_start else None),
        )
        assert summary.fatal is None, summary.errors
        return _rows(data_dir), sorted(p[:2] for p in prober.asked), prober.early()

    with_rows, with_pages, early = night("with", head_start=True)
    monkeypatch.setattr(LinkedInHeadStart, "start", lambda self, after: None)
    without_rows, without_pages, none_early = night("without", head_start=False)

    # A struck lead is on the list, and these others are set aside: that is the order they are asked in.
    ids = list(with_rows)
    assert early == [*ids[::2], ids[1]], "the sweep must have two left to ask"
    assert none_early == []
    assert with_pages == without_pages
    assert len({pid for pid, _url in with_pages}) == len(with_pages) == 6
    assert with_rows == without_rows
    assert list(with_rows.values()) == [("closed", 2, True), ("open", 1, True)] * 3


@pytest.mark.parametrize(
    "off", [{"lanes_enabled": ()}, {"lanes_enabled": ("stub",)}, {"death_probe_budget": 0}]
)
def test_without_the_linkedin_lane_or_a_budget_there_is_no_head_start(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, off: dict[str, object]
) -> None:
    _jobs(env, 1)
    started: list[object] = []
    monkeypatch.setattr(LinkedInHeadStart, "start", lambda self, after: started.append(after))
    prober = Prober()
    summary = _run(env, tmp_path / "apps", monkeypatch, prober, _scan(None), **off)
    assert summary.fatal is None, summary.errors
    assert started == []
    assert _beside_scan(tmp_path / "apps") is None


def test_a_head_start_that_fails_is_reported_and_the_sweep_asks_the_leads_page(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job, nobodys = _jobs(env, 2)
    _deliver_lead(get_engine(env), job)

    read = Event()

    def broken(*_args: object, **_kwargs: object) -> list[tuple[int, str]]:
        read.set()
        raise RuntimeError("no such table")

    monkeypatch.setattr(runner_mod, "linkedin_pages", broken)
    prober = Prober()
    summary = _run(env, tmp_path / "apps", monkeypatch, prober, _scan(read))

    assert summary.fatal is None, summary.errors
    assert any("cut short (RuntimeError: no such table)" in e for e in summary.errors)
    assert [(pid, url) for pid, url, _thread in prober.asked] == [(job, _page(0))]
    assert _rows(env)[job] == ("open", 1, True)
    assert _beside_scan(tmp_path / "apps") == {
        "asked": 0, "taken": 0, "seconds": 0, "left_due": 1
    }, f"{nobodys} is due again tomorrow"


def test_when_the_lanes_outlast_the_scan_the_sweep_asks_every_page(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else a user who watches few boards would never have these jobs asked about: they are left
    out of the sweep because they had their turn beside the scan, and here nothing had."""
    ids = _jobs(env, 3)
    _deliver_lead(get_engine(env), ids[0])
    told = Event()  # the scan has ended, and the run has seen the lanes still at work

    class Lane(StubLane):
        def collect(self, *args: Any) -> Any:
            assert told.wait(WAIT)
            return super().collect(*args)

    stop = LinkedInHeadStart.stop

    def noted(self: LinkedInHeadStart) -> None:
        stop(self)
        told.set()

    monkeypatch.setattr(LinkedInHeadStart, "stop", noted)
    prober = Prober()
    summary = _run(
        env, tmp_path / "apps", monkeypatch, prober, _scan(None), lane=Lane([])
    )

    assert summary.fatal is None, summary.errors
    assert sorted(pid for pid, _url, _thread in prober.asked) == ids
    assert prober.early() == []
    assert set(_rows(env).values()) == {("open", 1, True)}
    assert _beside_scan(tmp_path / "apps") is None


def test_the_ad_of_a_page_answered_early_is_still_read_against_the_rules(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T453: a live page whose text has changed since the lane stored it can rule the job out."""
    (job,) = _jobs(env, 1)
    ad = "<p>Now asks for a clearance.</p>"
    read: list[dict[int, str]] = []

    def live_text(_engine: Any, _settings: Any, ads: Any, _console: Any) -> tuple[list[str], set[int]]:
        read.append(dict(ads))
        return [], set()

    monkeypatch.setattr(runner_mod, "_reject_by_live_text", live_text)

    class Alive(Prober):
        def __call__(self, posting_id: int, url: str) -> Liveness:
            super().__call__(posting_id, url)
            return Liveness(posting_id, "alive", "refetch_ok", "HTTP 200", ad_html=ad)

    prober = Alive()
    summary = _run(env, tmp_path / "apps", monkeypatch, prober, _scan(prober.enough))

    assert summary.fatal is None, summary.errors
    assert prober.early() == [job]
    assert read[0] == {job: ad}, "the first reading of the run is the sweep's"


def test_a_sweep_that_fails_still_ends_it_before_the_shortlist_check(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shortlist check asks LinkedIn too, and one thread at a time may."""
    _jobs(env, 6)

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(runner_mod, "sweep_unwatched_deaths", broken)
    prober = Prober(enough=2)
    stopped = _held_at(3, prober, monkeypatch)
    alive_at_the_check: list[list[bool]] = []

    def at_the_check() -> None:
        threads = [head_start._thread for head_start in stopped]
        alive_at_the_check.append([t is not None and t.is_alive() for t in threads])

    prober.on_shortlist = at_the_check
    summary = _run(env, tmp_path / "apps", monkeypatch, prober, _scan(prober.enough))

    assert any("sweep failed (RuntimeError: disk I/O error)" in e for e in summary.errors)
    assert len(prober.early()) == 3, "it had begun, and had more to ask"
    assert alive_at_the_check == [[False]], "told to stop, and ended, before the check"
