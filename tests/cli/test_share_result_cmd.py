"""`boardwatch share-result` (T395) over a real store.

The network is blocked at the socket for every test here, and the browser is replaced by a
recorder: opening a URL is the only outward act the command may take, and only on `yes`.
"""

from __future__ import annotations

import hashlib
import json
import socket
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, insert
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.core.clock import utcnow
from boardwatch.reports.share_result import STATE_FILE
from boardwatch.store.applications import create_application, set_application_status
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.tables import jobs
from tests.conftest import write_bundled_role_taxonomy


@pytest.fixture()
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "config"
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(config))
    write_bundled_role_taxonomy(config)
    return tmp_path / "data"


@pytest.fixture()
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The URLs the browser was asked to open; any socket connection fails the test."""

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("share-result made a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    urls: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url, *a, **k: urls.append(url) or True)
    return urls


def _application(engine: Engine, *moves: str) -> None:
    applied = utcnow() - timedelta(days=30)
    with engine.begin() as conn:
        job = int(conn.execute(insert(jobs).values(created_at=applied)).inserted_primary_key[0])
        app_id = create_application(conn, job_id=job, status="applied", occurred_at=applied)
        for day, status in enumerate(moves, start=1):
            set_application_status(
                conn, application_id=app_id, to_status=status,  # type: ignore[arg-type]
                source="user", occurred_at=applied + timedelta(days=day),
            )


def _store(data_dir: Path, *ledger: tuple[str, ...]) -> None:
    engine = get_engine(data_dir)
    ensure_schema(engine)
    for moves in ledger:
        _application(engine, *moves)
    engine.dispose()


def _cli(data_dir: Path, answers: str):  # noqa: ANN202
    return CliRunner().invoke(app, ["--data-dir", str(data_dir), "share-result"], input=answers)


def _snapshot(data_dir: Path) -> dict[str, str]:
    conn = sqlite3.connect(f"file:{data_dir / 'boardwatch.db'}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )]
        return {
            t: hashlib.sha256(repr(conn.execute(
                f'SELECT * FROM "{t}" ORDER BY 1'  # noqa: S608
            ).fetchall()).encode()).hexdigest()
            for t in tables
        }
    finally:
        conn.close()


def test_the_defaults_share_counts_only_open_nothing_and_ask_later(
    data_dir: Path, opened: list[str]
) -> None:
    _store(data_dir, (), ("interviewing",))
    before = _snapshot(data_dir)

    result = _cli(data_dir, "\n\n")
    assert result.exit_code == 0, result.output
    assert '"interviews": 1' in result.output
    assert '"field"' not in result.output
    assert opened == []
    state = json.loads((data_dir / STATE_FILE).read_text())
    assert state["milestones"]["interviewed"]["answer"] == "later"
    assert _snapshot(data_dir) == before

    again = _cli(data_dir, "")
    assert again.exit_code == 0, again.output
    assert "reminded later" in again.output
    assert opened == []


def test_yes_opens_the_drafted_discussion_and_posts_nothing(
    data_dir: Path, opened: list[str]
) -> None:
    _store(data_dir, (), ("rejected",))
    result = _cli(data_dir, "2\nyes\n")
    assert result.exit_code == 0, result.output
    assert len(opened) == 1
    assert opened[0].startswith(
        "https://github.com/mit112/boardwatch/discussions/new?category=user-results&"
    )
    assert "Field%3A+software" in opened[0]
    assert "posts nothing" in result.output


def test_never_holds_across_runs_and_later_milestones(data_dir: Path, opened: list[str]) -> None:
    """Mutation watched failing: the answer kept in memory, not in the data dir."""
    _store(data_dir, ())
    assert _cli(data_dir, "1\nnever\n").exit_code == 0

    engine = get_engine(data_dir)
    _application(engine, "interviewing", "offer")
    engine.dispose()
    result = _cli(data_dir, "")
    assert result.exit_code == 0, result.output
    assert "will not ask again" in result.output
    assert "Level" not in result.output
    assert opened == []


def test_an_empty_ledger_has_nothing_to_share(data_dir: Path, opened: list[str]) -> None:
    _store(data_dir)
    result = _cli(data_dir, "")
    assert result.exit_code == 0
    assert "Nothing to share yet" in result.output
    assert not (data_dir / STATE_FILE).exists()


def test_an_absent_store_is_refused_and_not_created(data_dir: Path, opened: list[str]) -> None:
    result = _cli(data_dir, "")
    assert result.exit_code == 1
    assert not (data_dir / "boardwatch.db").exists()


@pytest.mark.parametrize("content", ["{\"never\": tr", "[]", '{"never": false, "milestones": {"applied": {}}}'])
def test_an_unreadable_answers_file_is_refused_and_kept(
    data_dir: Path, opened: list[str], content: str
) -> None:
    """It may hold "never": the command refuses rather than reset it or crash. Mutation watched
    failing: `load_state` without the shape check (a traceback, not exit 1 with the message)."""
    _store(data_dir, ())
    (data_dir / STATE_FILE).write_text(content)
    result = _cli(data_dir, "1\nyes\n")
    assert result.exit_code == 1, result.output
    assert "Delete it to be asked again" in " ".join(result.output.split())
    assert (data_dir / STATE_FILE).read_text() == content
    assert opened == []


def test_no_browser_points_to_the_printed_url(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, opened: list[str]
) -> None:
    monkeypatch.setattr("webbrowser.open", lambda *a, **k: False)
    _store(data_dir, ())
    result = _cli(data_dir, "1\nyes\n")
    assert result.exit_code == 0, result.output
    assert "copy the URL above" in " ".join(result.output.split())
    assert "Opened." not in result.output
