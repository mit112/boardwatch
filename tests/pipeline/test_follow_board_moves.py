"""D-669: use pipeline scan evidence, collapse dead alerts, and follow moves only by opt-in."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from shlex import join, split

import httpx
import pytest
import respx
from rich.console import Console
from sqlalchemy import Engine, insert, select
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.core.clock import utcnow
from boardwatch.core.models import BoardSnapshot
from boardwatch.core.settings import Settings, load_settings
from boardwatch.pipeline.death_probe import unreachable_by_the_scanner
from boardwatch.pipeline.runner import PipelineSummary, run_pipeline
from boardwatch.providers.registry import build_providers
from boardwatch.scan.apply import apply_board
from boardwatch.scan.board_moves import DeadBoard, follow_board_moves
from boardwatch.scan.coordinator import run_scan
from boardwatch.store import tables
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.posting_blobs import insert_posting
from boardwatch.store.queries import unwatch, upsert_watch

pytestmark = pytest.mark.usefixtures("no_real_sleep")
_PROVIDERS = build_providers()
# Ashby's hosted page for a board it does not know, asked once its posting API answers 404 (T455).
NO_HOSTED_BOARD = {"data": {"jobBoard": None}}


@pytest.fixture()
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Engine, Settings]:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    settings = load_settings(data_dir=tmp_path / "data").model_copy(update={"retry_attempts": 1})
    engine = get_engine(settings.data_dir)
    ensure_schema(engine)
    return engine, settings


def _watch(engine: Engine, slug: str, provider: str = "greenhouse") -> None:
    with engine.begin() as conn:
        upsert_watch(conn, provider=provider, slug=slug, name=f"Name {slug}", source="user")


def _run(engine: Engine, settings: Settings, *, skip_scan: bool = False) -> PipelineSummary:
    return run_pipeline(
        engine, settings, console=Console(quiet=True), out_root=settings.data_dir / "out",
        resume_path=settings.config_dir / "resume.yaml", skip_scan=skip_scan,
    )


def _dead_alerts(summary: PipelineSummary) -> list[str]:
    return [e for e in summary.errors if "boards dead for 3+ scans:" in e]


def test_collapse_is_bounded_but_funnel_has_every_dead_board(setup: tuple[Engine, Settings]) -> None:
    engine, settings = setup
    for i in range(12):
        _watch(engine, f"board{i:02}")
    with respx.mock as routes:
        routes.get().respond(404)
        first, second, third = [_run(engine, settings) for _ in range(3)]
        assert len(routes.calls) == 36, "default-off must not probe migration targets"
    assert len(_dead_alerts(third)) == 1
    alert = _dead_alerts(third)[0]
    assert alert == (
        "12 boards dead for 3+ scans: "
        + ", ".join(f"Name board{i:02} (greenhouse:board{i:02})" for i in range(10))
        + "; 2 more; full list in the funnel"
    )
    for summary in (first, second):
        assert not _dead_alerts(summary)
        assert all(any(e.startswith(f"board{i:02}:") for e in summary.errors) for i in range(12))
    assert not any(e.startswith("board") for e in third.errors)
    assert third.scan_boards_failed == 12
    assert third.funnel is not None and third.morning is not None
    funnel = json.loads(third.funnel.json_path.read_text())
    assert funnel["scan"]["dead_boards"] == [
        f"Name board{i:02} (greenhouse:board{i:02})" for i in range(12)
    ]
    rendered = third.funnel.markdown_path.read_text()
    assert all(f"greenhouse:board{i:02}" in rendered for i in range(12))
    assert third.morning.markdown_path.read_text().count(alert) == 1
    with engine.connect() as conn:
        row = conn.execute(select(tables.runs).where(tables.runs.c.id == third.run_id)).one()
    assert row.boards_failed == 12
    assert row.errors_json.count(alert) == 1


@pytest.mark.parametrize("interruption", ["ok", "lane", "standalone", "company", "provider"])
def test_only_pipeline_board_scans_define_the_streak(
    setup: tuple[Engine, Settings], interruption: str,
) -> None:
    engine, settings = setup
    _watch(engine, "acme")
    with respx.mock as routes:
        route = routes.get().respond(404)
        _run(engine, settings)
        second = _run(engine, settings)
        with engine.connect() as conn:
            company_id = conn.execute(select(tables.companies.c.id)).scalar_one()
        if interruption == "lane":
            apply_board(engine, BoardSnapshot(status="partial", postings=[], url="https://test"),
                        company_id, second.run_id, scan_kind="lane", lane="test")
        else:
            route.respond(200, json={"jobs": []})
            if interruption == "ok":
                _run(engine, settings)
            else:
                filters = {"company": "acme"} if interruption == "company" else (
                    {"provider": "greenhouse"} if interruption == "provider" else {}
                )
                run_scan(engine, settings, **filters)
        route.respond(404)
        third = _run(engine, settings)
        if interruption == "ok":
            assert not _dead_alerts(third)
            assert not _dead_alerts(_run(engine, settings))
            third = _run(engine, settings)
        assert len(_dead_alerts(third)) == 1


@pytest.mark.parametrize("failure", [405, 500, None])
def test_other_failures_never_collapse(setup: tuple[Engine, Settings], failure: int | None) -> None:
    engine, settings = setup
    _watch(engine, "dead")
    _watch(engine, "other")
    with respx.mock as routes:
        routes.get(_PROVIDERS["greenhouse"].board_url("dead")).respond(404)
        other = routes.get(_PROVIDERS["greenhouse"].board_url("other"))
        if failure is None:
            other.mock(side_effect=httpx.ReadTimeout("HTTP 404 is only message text"))
        else:
            other.respond(failure)
        summary = [_run(engine, settings) for _ in range(3)][-1]
    assert len(_dead_alerts(summary)) == 1
    assert "Name other" not in _dead_alerts(summary)[0]
    assert any(e.startswith("other:") for e in summary.errors)
    assert summary.scan_boards_failed == 2


@pytest.mark.parametrize("target", ["new", "watched", "absent", "error", "no-scan"])
def test_opt_in_moves_are_reversible_and_fail_open(
    setup: tuple[Engine, Settings], target: str,
) -> None:
    engine, settings = setup
    _watch(engine, "acme")
    if target == "watched":
        _watch(engine, "acme", "lever")
    with engine.begin() as conn:
        company_id = conn.execute(select(tables.companies.c.id).where(
            tables.companies.c.provider == "greenhouse"
        )).scalar_one()
        job_id = conn.execute(insert(tables.jobs).values(created_at=utcnow())).inserted_primary_key[0]
        insert_posting(conn,
            job_id=job_id, company_id=company_id, provider_posting_id="old", title="Old job",
            normalized_title="old job", url="https://test/old", locations_json=[],
            remote_policy="unknown", first_seen_at=utcnow(), last_seen_at=utcnow(),
            status="open", consecutive_missing=0, content_hash="old", body_text="Old job",
        )
    with respx.mock as routes:
        routes.get(_PROVIDERS["greenhouse"].board_url("acme")).respond(404)
        routes.get(_PROVIDERS["lever"].board_url("acme")).respond(200, json=[])
        _run(engine, settings)
        _run(engine, settings)
        if target == "no-scan":
            assert len(_dead_alerts(_run(engine, settings))) == 1
        settings = settings.model_copy(update={"follow_board_moves": True})
        routes.get(_PROVIDERS["lever"].board_url("acme")).respond(
            200, json=[{"id": "new"}] if target == "new" else []
        )
        if target == "error":
            routes.get(_PROVIDERS["lever"].board_url("acme")).mock(
                side_effect=httpx.ReadTimeout("probe timed out")
            )
        routes.get(_PROVIDERS["ashby"].board_url("acme")).respond(404)
        routes.get(_PROVIDERS["workable"].board_url("acme")).respond(404)
        before = len(routes.calls)
        summary = _run(engine, settings, skip_scan=target == "no-scan")
        calls = len(routes.calls) - before
    if target != "no-scan":
        assert len(_dead_alerts(summary)) == 1
    with engine.connect() as conn:
        rows = conn.execute(select(tables.companies).order_by(tables.companies.c.provider)).all()
        assert conn.execute(select(tables.postings.c.status)).scalar_one() == "open"
    old = next(r for r in rows if r.provider == "greenhouse")
    if target in ("new", "watched"):
        assert not old.watched
        new = next(r for r in rows if r.provider == "lever")
        assert new.watched and new.name == "Name acme"
        if target == "new":
            assert new.source == "user"
        undo = join(["boardwatch", "--data-dir", str(settings.data_dir),
                     "companies", "add", "greenhouse:acme"])
        if target == "new":
            undo += " && " + join(["boardwatch", "--data-dir", str(settings.data_dir),
                                   "companies", "remove", "lever:acme"])
        assert summary.funnel is not None and summary.morning is not None
        for artifact in (summary.funnel, summary.morning):
            assert artifact.markdown_path.read_text().count(undo) == 1
            assert len(json.loads(artifact.json_path.read_text())["board_moves"]) == 1
        if target == "watched":
            assert calls == 2, "already covered: only the two watched boards are fetched"
        with engine.connect() as conn:
            due = conn.execute(select(tables.postings.c.provider_posting_id).join(
                tables.companies, tables.companies.c.id == tables.postings.c.company_id,
            ).where(unreachable_by_the_scanner())).scalars().all()
        assert due == ["old"], "unwatch hands old postings to the existing death sweep"
        for command in undo.split(" && "):
            assert CliRunner().invoke(app, split(command)[1:]).exit_code == 0
        with engine.connect() as conn:
            watched = conn.execute(select(tables.companies.c.provider).where(
                tables.companies.c.watched.is_(True)
            )).scalars().all()
        assert sorted(watched) == (["greenhouse", "lever"] if target == "watched" else ["greenhouse"])
    else:
        assert old.watched and len(rows) == 1
        if target == "error":
            assert sum(e.startswith("board moves:") for e in summary.errors) == 1
            assert summary.morning is not None and summary.funnel is not None
            note = next(e for e in summary.errors if e.startswith("board moves:"))
            assert note in summary.morning.markdown_path.read_text()
            assert note in summary.funnel.markdown_path.read_text()
        if target == "no-scan":
            assert calls == 0


def test_a_board_that_is_itself_dead_does_not_cover_another(
    setup: tuple[Engine, Settings],
) -> None:
    engine, settings = setup
    _watch(engine, "acme")
    _watch(engine, "acme", "lever")
    settings = settings.model_copy(update={"follow_board_moves": True})
    with respx.mock as routes:
        routes.get().respond(404)
        for _ in range(3):
            _run(engine, settings)
    with engine.connect() as conn:
        watched = conn.execute(select(tables.companies.c.watched)).scalars().all()
    assert watched == [True, True]


def test_404_then_500_then_404_is_not_three_dead_scans(setup: tuple[Engine, Settings]) -> None:
    engine, settings = setup
    _watch(engine, "acme")
    board = _PROVIDERS["greenhouse"].board_url("acme")
    with respx.mock as routes:
        route = routes.get(board)
        last = None
        for status in (404, 500, 404):
            route.respond(status)
            last = _run(engine, settings)
    assert last is not None and not _dead_alerts(last)


def test_a_dead_alias_is_unwatched_by_id_and_the_healthy_alias_stays(
    setup: tuple[Engine, Settings],
) -> None:
    engine, settings = setup
    with engine.begin() as conn:
        for slug in ("ACME", "acme"):
            conn.execute(insert(tables.companies).values(
                name="Acme", provider="greenhouse", slug=slug, source="user", watched=True,
            ))
        rows = conn.execute(select(tables.companies.c.id, tables.companies.c.slug)).all()
        conn.execute(insert(tables.companies).values(
            name="Acme", provider="ashby", slug="acme", source="user", watched=True,
        ))
    dead = next(r.id for r in rows if r.slug == "acme")
    actions, errors = follow_board_moves(
        engine, settings, [DeadBoard(dead, "greenhouse", "acme", "Acme")]
    )
    assert not errors and len(actions) == 1
    with engine.connect() as conn:
        watched = dict(conn.execute(select(tables.companies.c.id, tables.companies.c.watched)).all())
    assert watched[dead] is False or watched[dead] == 0
    assert watched[next(r.id for r in rows if r.slug == "ACME")]


def test_another_employer_on_the_same_handle_neither_covers_nor_gets_renamed(
    setup: tuple[Engine, Settings],
) -> None:
    engine, settings = setup
    _watch(engine, "acme")
    with engine.begin() as conn:
        conn.execute(insert(tables.companies).values(
            name="Different Employer", provider="lever", slug="acme", source="lane", watched=False,
        ))
        conn.execute(insert(tables.companies).values(
            name="Other Watched", provider="ashby", slug="acme", source="user", watched=True,
        ))
        dead = conn.execute(select(tables.companies.c.id).where(
            tables.companies.c.provider == "greenhouse"
        )).scalar_one()
    with respx.mock as routes:
        routes.get(_PROVIDERS["lever"].board_url("acme")).respond(200, json=[{"id": "x"}])
        routes.get(_PROVIDERS["ashby"].board_url("acme")).respond(404)
        routes.get(_PROVIDERS["workable"].board_url("acme")).respond(404)
        actions, errors = follow_board_moves(
            engine, settings, [DeadBoard(dead, "greenhouse", "acme", "Name acme")]
        )
    assert actions == [] and errors == []
    with engine.connect() as conn:
        rows = {r.provider: r for r in conn.execute(select(tables.companies)).all()}
    assert rows["greenhouse"].watched and not rows["lever"].watched
    assert rows["lever"].name == "Different Employer"


def _dead_board(engine: Engine, slug: str) -> DeadBoard:
    _watch(engine, slug)
    with engine.connect() as conn:
        company_id = conn.execute(select(tables.companies.c.id).where(
            tables.companies.c.provider == "greenhouse", tables.companies.c.slug == slug,
        )).scalar_one()
    return DeadBoard(company_id, "greenhouse", slug, f"Name {slug}")


def test_a_later_candidates_error_does_not_veto_an_earlier_ok(
    setup: tuple[Engine, Settings],
) -> None:
    """T381: Workable answers 429 once a client asks for a few absent accounts. It is the last
    target, and the first OK in target order is chosen, so its error cannot change the choice."""
    engine, settings = setup
    board = _dead_board(engine, "acme")
    with respx.mock as routes:
        routes.get(_PROVIDERS["lever"].board_url("acme")).respond(200, json=[{"id": "x"}])
        workable = routes.get(_PROVIDERS["workable"].board_url("acme")).respond(429)
        actions, errors = follow_board_moves(engine, settings, [board])
    assert errors == [] and len(actions) == 1 and "to lever:acme" in actions[0]
    assert workable.call_count == 0, "no candidate after the first OK is asked"


def test_a_provider_that_failed_is_not_asked_again_in_the_same_run(
    setup: tuple[Engine, Settings],
) -> None:
    """T381: each dead board's Workable ask was retried into the same throttle. After the first
    failure the rest are refused without a request, and each board still keeps its watch."""
    engine, settings = setup
    boards = [_dead_board(engine, slug) for slug in ("acme", "beta")]
    with respx.mock as routes:
        for slug in ("acme", "beta"):
            routes.get(_PROVIDERS["lever"].board_url(slug)).respond(404)
            routes.get(_PROVIDERS["ashby"].board_url(slug)).respond(404)
        routes.post(host="jobs.ashbyhq.com").respond(json=NO_HOSTED_BOARD)
        routes.route(host="api.eu.lever.co").respond(404)  # Lever asks its EU host too (T445)
        workable = routes.route(host="apply.workable.com").respond(429)
        actions, errors = follow_board_moves(engine, settings, boards)
    assert actions == [] and workable.call_count == 1
    assert errors == [
        "board moves: greenhouse:acme: workable:acme returned error",
        "board moves: greenhouse:beta: workable:beta not asked: workable throttled earlier",
    ]
    with engine.connect() as conn:
        assert all(conn.execute(select(tables.companies.c.watched)).scalars().all())


def test_one_boards_bad_answer_does_not_refuse_the_provider_for_the_next(
    setup: tuple[Engine, Settings],
) -> None:
    """T381 review: only a throttle (429) or an unreachable host refuses a provider for the rest
    of the call. A malformed answer for one slug is that board's own problem."""
    engine, settings = setup
    boards = [_dead_board(engine, slug) for slug in ("acme", "beta")]
    with respx.mock as routes:
        routes.get(_PROVIDERS["lever"].board_url("acme")).respond(200, json={"not": "a list"})
        routes.get(_PROVIDERS["lever"].board_url("beta")).respond(200, json=[{"id": "x"}])
        actions, errors = follow_board_moves(engine, settings, boards)
    assert errors == ["board moves: greenhouse:acme: lever:acme returned error"]
    assert len(actions) == 1 and "to lever:beta" in actions[0]


def test_one_boards_unreadable_answer_does_not_refuse_the_provider_for_the_next(
    setup: tuple[Engine, Settings],
) -> None:
    """T381 verification: a corrupt response raises without a status and reads as UNREACHABLE,
    and it can be one slug's own answer, so only a 429 refuses a provider."""
    engine, settings = setup
    boards = [_dead_board(engine, slug) for slug in ("acme", "beta")]
    with respx.mock as routes:
        routes.get(_PROVIDERS["lever"].board_url("acme")).mock(
            side_effect=httpx.DecodingError("corrupt body")
        )
        routes.get(_PROVIDERS["lever"].board_url("beta")).respond(200, json=[{"id": "x"}])
        actions, errors = follow_board_moves(engine, settings, boards)
    assert errors == ["board moves: greenhouse:acme: lever:acme returned unreachable"]
    assert len(actions) == 1 and "to lever:beta" in actions[0]


def _dead_ashby_board(
    engine: Engine, urls: list[str], slug: str = "lendable"
) -> DeadBoard:
    """A watched Ashby board with one open posting per url, the last url seen most recently."""
    now = utcnow()
    with engine.begin() as conn:
        upsert_watch(conn, provider="ashby", slug=slug, name="Lendable", source="user")
        company_id = conn.execute(select(tables.companies.c.id)).scalar_one()
        for i, url in enumerate(urls):
            job_id = conn.execute(
                insert(tables.jobs).values(created_at=now)
            ).inserted_primary_key[0]
            insert_posting(conn,
                job_id=job_id, company_id=company_id, provider_posting_id=f"p{i}", title="Job",
                normalized_title="job", url=url, locations_json=[], remote_policy="unknown",
                first_seen_at=now, last_seen_at=now + timedelta(minutes=i), status="open",
                consecutive_missing=0, content_hash=f"h{i}", body_text="Job",
            )
    return DeadBoard(company_id, "ashby", slug, "Lendable")


def _watched(engine: Engine) -> set[tuple[str, str]]:
    with engine.connect() as conn:
        rows = conn.execute(select(tables.companies.c.provider, tables.companies.c.slug).where(
            tables.companies.c.watched.is_(True))).all()
    return {(r.provider, r.slug) for r in rows}


OLD_LINK = "https://jobs.ashbyhq.com/lendable/11111111-1111-1111-1111-111111111111"
NEW_LINK = "https://jobs.ashbyhq.com/Zable/22222222-2222-2222-2222-222222222222"


def test_a_board_renamed_on_its_own_ats_is_followed_by_its_job_links(
    setup: tuple[Engine, Settings],
) -> None:
    """T444: `ashby:lendable` answers 404 and its last listings linked every job under `Zable`. The
    same-handle candidates on other providers can never find that name."""
    engine, settings = setup
    board = _dead_ashby_board(engine, [OLD_LINK, *[NEW_LINK] * 5])
    with respx.mock as routes:
        routes.get(_PROVIDERS["ashby"].board_url("Zable")).respond(200, json={"jobs": [{"id": "x"}]})
        actions, errors = follow_board_moves(engine, settings, [board])
        assert len(routes.calls) == 1, "the named board is asked first and nothing else is"
    assert errors == []
    assert len(actions) == 1 and actions[0].startswith("Moved ashby:lendable to ashby:Zable. Undo:")
    assert _watched(engine) == {("ashby", "Zable")}
    with engine.connect() as conn:
        assert conn.execute(select(tables.companies.c.name).where(
            tables.companies.c.slug == "Zable")).scalar_one() == "Lendable"
        assert set(conn.execute(select(tables.postings.c.status)).scalars()) == {"open"}


def test_a_board_the_user_removed_is_never_the_target_of_a_move(
    setup: tuple[Engine, Settings],
) -> None:
    """T524: a printed undo is `add <old> && remove <new>`. The old board is still dead the next
    night, and the same move would take back the removal the user just made."""
    engine, settings = setup
    board = _dead_ashby_board(engine, [NEW_LINK] * 5)
    with respx.mock as routes:
        routes.get(_PROVIDERS["ashby"].board_url("Zable")).respond(200, json={"jobs": [{"id": "x"}]})
        moved, _ = follow_board_moves(engine, settings, [board])
        assert len(moved) == 1
        with engine.begin() as conn:
            upsert_watch(conn, provider="ashby", slug="lendable", name="Lendable", source="user")
            unwatch(conn, provider="ashby", slug="Zable")
        actions, errors = follow_board_moves(engine, settings, [board])
    assert actions == [] and errors == []
    assert _watched(engine) == {("ashby", "lendable")}


def test_a_rename_already_watched_only_drops_the_old_watch(
    setup: tuple[Engine, Settings],
) -> None:
    """The new board may be stored under another name and another case: the links are the evidence."""
    engine, settings = setup
    board = _dead_ashby_board(engine, [NEW_LINK] * 5)
    with engine.begin() as conn:
        upsert_watch(conn, provider="ashby", slug="zable", name="Zable Cards", source="user")
    with respx.mock:  # no route: any request fails the test
        actions, errors = follow_board_moves(engine, settings, [board])
    assert errors == []
    assert len(actions) == 1 and "already watched on ashby:zable" in actions[0]
    assert _watched(engine) == {("ashby", "zable")}


def test_a_namesake_on_another_provider_does_not_hide_a_rename(
    setup: tuple[Engine, Settings],
) -> None:
    """A watched `lever:lendable` of the same name covers the old handle, never the named board."""
    engine, settings = setup
    board = _dead_ashby_board(engine, [NEW_LINK] * 5)
    with engine.begin() as conn:
        upsert_watch(conn, provider="lever", slug="lendable", name="Lendable", source="user")
    with respx.mock as routes:
        routes.get(_PROVIDERS["ashby"].board_url("Zable")).respond(200, json={"jobs": [{"id": "x"}]})
        actions, errors = follow_board_moves(engine, settings, [board])
    assert errors == [] and len(actions) == 1
    assert _watched(engine) == {("ashby", "Zable"), ("lever", "lendable")}


def test_an_embedded_greenhouse_link_names_no_board(setup: tuple[Engine, Settings]) -> None:
    """`/embed/job_app?for=acme` parses as a board called `embed`, which a store may hold."""
    engine, settings = setup
    board = _dead_board(engine, "acme")
    _watch(engine, "embed")
    now = utcnow()
    with engine.begin() as conn:
        job_id = conn.execute(insert(tables.jobs).values(created_at=now)).inserted_primary_key[0]
        insert_posting(conn,
            job_id=job_id, company_id=board.company_id, provider_posting_id="1", title="Job",
            normalized_title="job", url="https://boards.greenhouse.io/embed/job_app?for=acme&token=1",
            locations_json=[], remote_policy="unknown", first_seen_at=now, last_seen_at=now,
            status="open", consecutive_missing=0, content_hash="h", body_text="Job",
        )
    with respx.mock as routes:
        routes.get().respond(404)
        actions, _errors = follow_board_moves(engine, settings, [board])
    assert actions == []
    assert _watched(engine) == {("greenhouse", "acme"), ("greenhouse", "embed")}


@pytest.mark.parametrize("links", [
    [NEW_LINK, OLD_LINK, NEW_LINK],                                          # two boards named
    [NEW_LINK, "https://jobs.ashbyhq.com/other/33333333-3333-3333-3333-333333333333"],
    [NEW_LINK, "https://careers.lendable.example/jobs/1"],                   # an employer's own page
    ["https://boards.greenhouse.io/zable/jobs/1"],                           # another provider
    [OLD_LINK.replace("lendable", "Lendable")],                              # the same board
    [OLD_LINK.replace("lendable", "%6Cendable")],                            # the same, encoded
    [],
])
def test_links_that_do_not_name_one_other_board_move_nothing(
    setup: tuple[Engine, Settings], links: list[str],
) -> None:
    engine, settings = setup
    board = _dead_ashby_board(engine, links)
    with respx.mock as routes:
        routes.get().respond(404)
        actions, _errors = follow_board_moves(engine, settings, [board])
        asked = [str(c.request.url) for c in routes.calls]
    assert actions == []
    assert not any("ashbyhq.com" in url for url in asked), asked
    assert _watched(engine) == {("ashby", "lendable")}


def test_a_slug_stored_percent_encoded_is_not_renamed_to_itself(
    setup: tuple[Engine, Settings],
) -> None:
    engine, settings = setup
    link = NEW_LINK.replace("Zable", "Verne%20Robotics")
    board = _dead_ashby_board(engine, [link], slug="Verne%20Robotics")
    with respx.mock as routes:
        routes.get().respond(404)
        actions, errors = follow_board_moves(engine, settings, [board])
        assert not any("ashbyhq.com" in str(c.request.url) for c in routes.calls)
    assert actions == [] and errors == []


@pytest.mark.parametrize("answer", [404, 500])
def test_a_rename_whose_new_board_does_not_answer_moves_nothing(
    setup: tuple[Engine, Settings], answer: int,
) -> None:
    engine, settings = setup
    board = _dead_ashby_board(engine, [NEW_LINK] * 5)
    with respx.mock as routes:
        routes.get(_PROVIDERS["ashby"].board_url("Zable")).respond(answer)
        routes.post(host="jobs.ashbyhq.com").respond(json=NO_HOSTED_BOARD)
        routes.get().respond(404)
        actions, errors = follow_board_moves(engine, settings, [board])
    assert actions == [] and len(errors) == (1 if answer == 500 else 0)
    assert _watched(engine) == {("ashby", "lendable")}


def test_a_move_is_not_recorded_as_a_removal_by_the_user(setup: tuple[Engine, Settings]) -> None:
    engine, settings = setup
    board = _dead_ashby_board(engine, [NEW_LINK] * 5)
    with respx.mock as routes:
        routes.get(_PROVIDERS["ashby"].board_url("Zable")).respond(200, json={"jobs": [{"id": "x"}]})
        follow_board_moves(engine, settings, [board])
    with engine.connect() as conn:
        assert set(conn.execute(select(tables.companies.c.removed_at)).scalars()) == {None}
