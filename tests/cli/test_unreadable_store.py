"""A store another process holds is refused in words by every command that checks its schema.

The lock is real: a second connection in EXCLUSIVE locking mode with an open write. An ordinary
writer does not stop a WAL reader, so nothing weaker reaches the schema check.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.store.db import DB_FILENAME, ensure_schema, get_engine


@pytest.mark.parametrize("command", [
    ["arming"],
    ["coverage"],
    ["doctor", "--offline"],
    ["gaps"],
    ["postings", "reparse-bodies", "--provider", "workday"],
    ["seeds"],
    ["share-result"],
    ["stats", "outcomes"],
], ids=" ".join)
def test_a_locked_current_store_is_busy_not_absent_or_old(
    command: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.toml").write_text("busy_timeout_ms = 100\n", encoding="utf-8")
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(config))
    data_dir = tmp_path / "data"
    engine = get_engine(data_dir)
    ensure_schema(engine)
    engine.dispose()  # a pooled connection would refuse the lock

    locker = sqlite3.connect(data_dir / DB_FILENAME)
    try:
        locker.execute("PRAGMA locking_mode=EXCLUSIVE")
        locker.execute("BEGIN EXCLUSIVE")
        locker.execute("UPDATE alembic_version SET version_num = version_num")
        result = CliRunner().invoke(app, ["--data-dir", str(data_dir), *command])
    finally:
        locker.close()

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    said = " ".join(result.output.split())
    assert "the store cannot be read right now: database is locked" in said
    assert "ABSENT" not in said
    assert "needs migration" not in said
