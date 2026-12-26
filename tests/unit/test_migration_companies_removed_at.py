"""T524 migration: `companies` gains the nullable `removed_at`, and keeps every row it had.

Stepped from the prior revision with seeded rows; a down/up round trip would prove nothing.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, inspect, text

BASE = "p_pending_details"
HEAD = "p_companies_removed_at"
ROWS = [("acme", "lane", 0), ("beta", "user", 0), ("gamma", "registry", 1)]


def _cfg(db: Path) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", "src/boardwatch/store/migrations")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    return cfg


def _seed(engine: Engine) -> None:
    with engine.begin() as conn:
        for slug, source, watched in ROWS:
            conn.execute(
                text("INSERT INTO companies (name, provider, slug, source, watched)"
                     " VALUES ('N', 'greenhouse', :slug, :source, :watched)"),
                {"slug": slug, "source": source, "watched": watched},
            )


def _rows(engine: Engine) -> list[tuple[object, ...]]:
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(
            text("SELECT slug, source, watched FROM companies ORDER BY id"))]


def _has_column(engine: Engine) -> bool:
    return any(c["name"] == "removed_at" for c in inspect(engine).get_columns("companies"))


def test_existing_boards_carry_no_removal_and_are_otherwise_unchanged(tmp_path: Path) -> None:
    db = tmp_path / "step.db"
    engine = create_engine(f"sqlite:///{db}")
    command.upgrade(_cfg(db), BASE)
    _seed(engine)
    assert not _has_column(engine)
    command.upgrade(_cfg(db), HEAD)
    assert _rows(engine) == ROWS
    with engine.connect() as conn:
        assert conn.execute(text("SELECT removed_at FROM companies")).scalars().all() == [None] * 3


def test_the_upgrade_is_safe_to_retry_and_the_downgrade_keeps_the_rows(tmp_path: Path) -> None:
    db = tmp_path / "retry.db"
    engine = create_engine(f"sqlite:///{db}")
    command.upgrade(_cfg(db), HEAD)
    _seed(engine)
    command.stamp(_cfg(db), BASE)  # the column exists, the revision was never stamped
    command.upgrade(_cfg(db), HEAD)
    assert _has_column(engine)
    command.downgrade(_cfg(db), BASE)
    assert not _has_column(engine)
    assert _rows(engine) == ROWS
