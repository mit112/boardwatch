"""T354 migration: the retry after an interrupted upgrade still creates the index.

The table and its index are created separately so a run interrupted between
CREATE TABLE and CREATE INDEX does not skip the index on retry. Stepped from
the prior revision with a seeded company row, and stamped back to simulate the
half-applied state.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

BASE = "perf_support_posting_location"
HEAD = "p_pending_details"
MIGRATIONS = Path("src/boardwatch/store/migrations")


def _cfg(db: Path) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    return cfg


def _seed_company(engine) -> None:  # type: ignore[no-untyped-def]
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO companies (id, name, provider, slug, source, watched) "
                "VALUES (1, 'Acme', 'workday', 'acme.wd5.myworkdayjobs.com/acme/AcmeCareers', "
                "'user', 1)"
            )
        )


def test_the_table_and_index_arrive_at_the_head(tmp_path: Path) -> None:
    db = tmp_path / "step.db"
    engine = create_engine(f"sqlite:///{db}")
    command.upgrade(_cfg(db), BASE)
    _seed_company(engine)
    assert "pending_details" not in inspect(engine).get_table_names()

    command.upgrade(_cfg(db), HEAD)

    assert "pending_details" in inspect(engine).get_table_names()
    indexes = {idx["name"] for idx in inspect(engine).get_indexes("pending_details")}
    assert indexes == {"ix_pending_details_company"}


def test_a_retry_after_table_created_but_index_missing_creates_the_index(
    tmp_path: Path,
) -> None:
    """An interrupted upgrade left the table in place with no index and the
    revision stamped back at BASE: the retry must create the index, not skip
    it because the table exists."""
    db = tmp_path / "retry.db"
    engine = create_engine(f"sqlite:///{db}")
    command.upgrade(_cfg(db), HEAD)
    _seed_company(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX ix_pending_details_company"))
    command.stamp(_cfg(db), BASE)

    command.upgrade(_cfg(db), HEAD)

    indexes = {idx["name"] for idx in inspect(engine).get_indexes("pending_details")}
    assert indexes == {"ix_pending_details_company"}
    # And the downgrade still removes the table.
    command.downgrade(_cfg(db), BASE)
    assert "pending_details" not in inspect(engine).get_table_names()


def test_a_retry_with_the_index_already_present_is_a_no_op(tmp_path: Path) -> None:
    """The other half: upgrade on a store that already has both must not fail
    with 'index already exists'."""
    db = tmp_path / "again.db"
    engine = create_engine(f"sqlite:///{db}")
    command.upgrade(_cfg(db), HEAD)
    command.stamp(_cfg(db), BASE)
    command.upgrade(_cfg(db), HEAD)
    indexes = {idx["name"] for idx in inspect(engine).get_indexes("pending_details")}
    assert indexes == {"ix_pending_details_company"}
