"""T502 (D-804): a board that has failed for three days is told apart from one night's fault."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from rich.console import Console
from sqlalchemy import Engine, select, update

from boardwatch.core.clock import utcnow
from boardwatch.core.models import BoardSnapshot
from boardwatch.core.settings import Settings, load_settings
from boardwatch.pipeline.runner import PipelineSummary, run_pipeline
from boardwatch.providers.registry import build_providers
from boardwatch.scan.apply import apply_board
from boardwatch.store import tables
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.queries import upsert_watch

pytestmark = pytest.mark.usefixtures("no_real_sleep")
_URL = build_providers()["greenhouse"].board_url


@pytest.fixture()
def _starts_at_noon(monkeypatch: pytest.MonkeyPatch) -> None:
    """The clock runs on from noon UTC, so no test sees the date change under it (T536)."""
    now = utcnow()
    shift = datetime.combine(now.date(), time(12)) - now
    real = utcnow

    def from_noon() -> datetime:
        return real() + shift

    for name, module in list(sys.modules.items()):
        # Not `core.clock` itself: a module first imported during the test would keep the shift.
        if name == __name__ or (name.startswith("boardwatch.") and name != "boardwatch.core.clock"):
            if getattr(module, "utcnow", None) is real:
                monkeypatch.setattr(module, "utcnow", from_noon)


@pytest.fixture()
def setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _starts_at_noon: None,
) -> tuple[Engine, Settings]:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    settings = load_settings(data_dir=tmp_path / "data").model_copy(update={"retry_attempts": 1})
    engine = get_engine(settings.data_dir)
    ensure_schema(engine)
    return engine, settings


def _watch(engine: Engine, *slugs: str) -> None:
    with engine.begin() as conn:
        for slug in slugs:
            upsert_watch(conn, provider="greenhouse", slug=slug, name=f"Name {slug}", source="user")


def _run(engine: Engine, settings: Settings) -> PipelineSummary:
    return run_pipeline(
        engine, settings, console=Console(quiet=True), out_root=settings.data_dir / "out",
        resume_path=settings.config_dir / "resume.yaml", skip_scan=False,
    )


def _day_passes(engine: Engine, days: int = 1) -> None:
    """Every scan so far moves `days` into the past, which is what waiting does to them."""
    with engine.begin() as conn:
        for row in conn.execute(select(tables.board_scans)).all():
            conn.execute(update(tables.board_scans).where(tables.board_scans.c.id == row.id).values(
                started_at=row.started_at - timedelta(days=days),
                finished_at=row.finished_at - timedelta(days=days),
            ))


def _nights(
    engine: Engine, settings: Settings, answers: list[object], slug: str = "acme",
) -> PipelineSummary:
    """One run a night, with the board's answer that night; the last run is tonight's."""
    summary = None
    with respx.mock as routes:
        route = routes.get(_URL(slug))
        for night, answer in enumerate(answers):
            if night:
                _day_passes(engine)
            if answer == "ok":
                route.respond(200, json={"jobs": []})
            elif isinstance(answer, int):
                route.respond(answer)
            else:
                route.mock(side_effect=answer)
            summary = _run(engine, settings)
    assert summary is not None
    return summary


def _alerts(summary: PipelineSummary) -> list[str]:
    return [e for e in summary.errors if "failed every scan for 3+ days" in e]


def _ago(days: int) -> date:
    return (utcnow() - timedelta(days=days)).date()


@pytest.mark.parametrize("failure", [403, 422, 500, httpx.ReadTimeout("timed out")])
def test_a_board_failing_for_three_days_is_listed_apart_with_the_day_it_last_worked(
    setup: tuple[Engine, Settings], failure: object,
) -> None:
    engine, settings = setup
    _watch(engine, "acme")
    summary = _nights(engine, settings, ["ok", failure, failure, failure, failure])
    assert _alerts(summary) == [
        f"1 boards failed every scan for 3+ days: Name acme (greenhouse:acme), "
        f"last worked {_ago(4)}; full list in the funnel"
    ]
    assert not any(e.startswith("acme:") for e in summary.errors), "and not among the night's own"
    assert summary.funnel is not None and summary.morning is not None
    listed = json.loads(summary.funnel.json_path.read_text())["scan"]["silent_boards"]
    assert [row["board"] for row in listed] == [
        f"Name acme (greenhouse:acme), last worked {_ago(4)}"
    ]
    assert _URL("acme").split("?")[0] in listed[0]["error"], "the funnel says why"
    rendered = summary.funnel.markdown_path.read_text()
    assert f"- {listed[0]['board']}: {listed[0]['error']}" in rendered
    assert summary.morning.markdown_path.read_text().count(_alerts(summary)[0]) == 1


@pytest.mark.parametrize("nights", [
    ["ok", 500], ["ok", 500, 500, 500],  # one night, and two days after the first failure
    [500, 500, "ok", 500, 500, 500],  # it worked in between: the days start again
])
def test_a_board_failing_for_less_stays_among_the_nights_own_errors(
    setup: tuple[Engine, Settings], nights: list[object],
) -> None:
    engine, settings = setup
    _watch(engine, "acme")
    summary = _nights(engine, settings, nights)
    assert not _alerts(summary)
    assert sum(e.startswith("acme:") for e in summary.errors) == 1
    assert summary.funnel is not None
    assert json.loads(summary.funnel.json_path.read_text())["scan"]["silent_boards"] == []


def test_one_failure_after_a_week_without_runs_is_one_nights_fault(
    setup: tuple[Engine, Settings],
) -> None:
    engine, settings = setup
    _watch(engine, "acme")
    _nights(engine, settings, ["ok"])
    _day_passes(engine, 7)
    summary = _nights(engine, settings, [500])
    assert not _alerts(summary)
    assert any(e.startswith("acme:") for e in summary.errors)


@pytest.mark.parametrize("status", ["complete", "partial", "unchanged", "head"])
def test_every_answer_that_is_no_failure_counts_as_working(
    setup: tuple[Engine, Settings], status: str,
) -> None:
    engine, settings = setup
    _watch(engine, "acme")
    _nights(engine, settings, [500, 500, "ok"])
    with engine.begin() as conn:
        conn.execute(update(tables.board_scans).where(tables.board_scans.c.status == "complete")
                     .values(status=status))
    _day_passes(engine)
    assert not _alerts(_nights(engine, settings, [500, 500]))


def test_a_board_that_works_tonight_is_not_listed_whatever_came_before(
    setup: tuple[Engine, Settings],
) -> None:
    engine, settings = setup
    _watch(engine, "acme")
    assert not _alerts(_nights(engine, settings, [500, 500, 500, 500, "ok"]))


def test_a_bad_night_does_not_push_the_silent_boards_out_of_the_morning_report(
    setup: tuple[Engine, Settings],
) -> None:
    """The morning report prints the first `MARKDOWN_ALERT_LIMIT` lines and counts the rest."""
    engine, settings = setup
    others = [f"night{i:02}" for i in range(20)]
    _watch(engine, "silent", *others)
    # Refused before anything is fetched, so their lines are written first.
    with engine.begin() as conn:
        for i in range(10):
            upsert_watch(conn, provider="workday", slug=f"bad{i}", name="Bad", source="user")
    with respx.mock as routes:
        routes.get(_URL("silent")).respond(500)
        night = [routes.get(_URL(slug)) for slug in others]
        for route in night:
            route.respond(200, json={"jobs": []})
        _run(engine, settings)
        _day_passes(engine, 3)
        for route in night:
            route.respond(500)
        summary = _run(engine, settings)
    assert sum(e.startswith("night") for e in summary.errors) == 20
    assert summary.morning is not None
    assert _alerts(summary)[0] in summary.morning.markdown_path.read_text()


def test_a_board_somebody_dropped_leaves_the_list(setup: tuple[Engine, Settings]) -> None:
    engine, settings = setup
    _watch(engine, "acme", "other")
    with respx.mock as routes:
        routes.get().respond(500)
        _run(engine, settings)
        _day_passes(engine, 3)
        with engine.begin() as conn:
            conn.execute(update(tables.companies).where(tables.companies.c.slug == "acme")
                         .values(watched=False))
        summary = _run(engine, settings)
    assert len(_alerts(summary)) == 1
    assert "greenhouse:other" in _alerts(summary)[0] and "acme" not in _alerts(summary)[0]


def test_a_board_that_never_worked_says_since_when_it_was_tried(
    setup: tuple[Engine, Settings],
) -> None:
    engine, settings = setup
    _watch(engine, "acme")
    summary = _nights(engine, settings, [422, 422, 422, 422])
    assert _alerts(summary) == [
        f"1 boards failed every scan for 3+ days: Name acme (greenhouse:acme), "
        f"never worked, first tried {_ago(3)}; full list in the funnel"
    ]


def test_a_lanes_read_of_the_employer_is_not_the_board_working(
    setup: tuple[Engine, Settings],
) -> None:
    engine, settings = setup
    _watch(engine, "acme")
    before = _nights(engine, settings, ["ok", 500, 500])
    with engine.connect() as conn:
        company_id = conn.execute(select(tables.companies.c.id)).scalar_one()
    apply_board(engine, BoardSnapshot(status="partial", postings=[], url="https://test"),
                company_id, before.run_id, scan_kind="lane", lane="test")
    _day_passes(engine)
    summary = _nights(engine, settings, [500, 500])
    assert len(_alerts(summary)) == 1 and f"last worked {_ago(4)}" in _alerts(summary)[0]


def test_a_board_dead_for_days_is_named_once_and_still_followed(
    setup: tuple[Engine, Settings],
) -> None:
    """404 for three scans in a day is the dead list's; for three days it is this one's. What acts
    on dead boards (`follow_board_moves`) must keep seeing both."""
    engine, settings = setup
    _watch(engine, "old", "new", "fine")
    settings = settings.model_copy(update={"follow_board_moves": True})
    providers = build_providers()
    with respx.mock as routes:
        old = routes.get(_URL("old"))
        new = routes.get(_URL("new"))
        old.respond(404)
        routes.get(_URL("fine")).respond(200, json={"jobs": []})
        for slug in ("old", "new"):
            for provider in ("lever", "ashby", "workable"):
                routes.get(providers[provider].board_url(slug)).respond(404)
        routes.post().respond(200, json={"data": {"jobBoard": None}})
        routes.get(providers["lever"].board_url("old")).respond(200, json=[{"id": "x"}])
        new.respond(200, json={"jobs": []})
        _run(engine, settings.model_copy(update={"follow_board_moves": False}))
        _day_passes(engine, 3)
        new.respond(404)
        for _ in range(2):
            _run(engine, settings.model_copy(update={"follow_board_moves": False}))
        summary = _run(engine, settings)
    dead = [e for e in summary.errors if "boards dead for 3+ scans:" in e]
    assert len(dead) == 1 and "greenhouse:new" in dead[0] and "greenhouse:old" not in dead[0]
    assert len(_alerts(summary)) == 1 and "greenhouse:old" in _alerts(summary)[0]
    assert "greenhouse:new" not in _alerts(summary)[0]
    assert summary.funnel is not None
    scan = json.loads(summary.funnel.json_path.read_text())["scan"]
    assert scan["dead_boards"] == ["Name new (greenhouse:new)"]
    assert [b["board"] for b in scan["silent_boards"]] == [
        f"Name old (greenhouse:old), never worked, first tried {_ago(3)}"
    ]
    with engine.connect() as conn:
        watched = set(conn.execute(select(tables.companies.c.provider, tables.companies.c.slug).where(
            tables.companies.c.watched.is_(True))).all())
    assert ("lever", "old") in watched and ("greenhouse", "old") not in watched


def test_a_board_that_went_silent_after_a_break_is_the_newer_one(
    setup: tuple[Engine, Settings],
) -> None:
    """`idle` last worked long before `acme`, but was not asked again until after `acme` failed."""
    engine, settings = setup
    _watch(engine, "idle")
    _nights(engine, settings, ["ok"], "idle")
    _day_passes(engine, 10)
    with engine.begin() as conn:
        conn.execute(update(tables.companies).values(watched=False))
    _watch(engine, "acme")
    _nights(engine, settings, ["ok", 500])
    _day_passes(engine)
    with engine.begin() as conn:
        conn.execute(update(tables.companies).values(watched=True))
    with respx.mock as routes:
        routes.get().respond(500)
        _run(engine, settings)
        _day_passes(engine, 3)
        summary = _run(engine, settings)
    alert = _alerts(summary)[0]
    assert alert.index("greenhouse:idle") < alert.index("greenhouse:acme")


def test_the_board_that_went_silent_last_comes_first_and_the_line_is_bounded(
    setup: tuple[Engine, Settings],
) -> None:
    engine, settings = setup
    slugs = [f"b{i:02}" for i in range(12)]
    _watch(engine, *slugs)
    with respx.mock as routes:
        board = {slug: routes.get(_URL(slug)) for slug in slugs}
        for night in range(14):  # b01 fails from night 1, b02 from night 2, ...; b00 never worked
            if night:
                _day_passes(engine)
            for i, slug in enumerate(slugs):
                if night >= i:
                    board[slug].respond(500)
                else:
                    board[slug].respond(200, json={"jobs": []})
            summary = _run(engine, settings)
    # Tonight is night 13. b11 failed on nights 11, 12 and 13: two days, so it is not listed.
    newest_first = [f"b{i:02}" for i in range(10, -1, -1)]
    assert summary.funnel is not None
    scan = json.loads(summary.funnel.json_path.read_text())["scan"]
    assert [b["board"].split(":")[1].split(")")[0] for b in scan["silent_boards"]] == newest_first
    assert scan["silent_boards"][0]["board"].endswith(f"last worked {_ago(4)}")
    alert = _alerts(summary)[0]
    assert alert.startswith("11 boards failed") and "; 1 more; full list in the funnel" in alert
    assert "b01" in alert and "b00" not in alert
    assert sum(e.startswith("b11:") for e in summary.errors) == 1
