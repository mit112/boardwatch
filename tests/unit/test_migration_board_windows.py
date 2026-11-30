"""T340 slice 2: `board_windows` is created and `board_scans` gains `released_after`.

Stepped from the prior revision with a seeded scan row (a down/up round trip would drop the column
and prove nothing about the old rows). A retry on an already-migrated store must not fail, and the
downgrade keeps every scan row.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, inspect, text

BASE = "p_board_scans_head"
HEAD = "p_board_windows"
MIGRATIONS = Path("src/boardwatch/store/migrations")


def _cfg(db: Path) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    return cfg


def _seed(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO runs (id, started_at, boards_attempted) "
                          "VALUES (1, '2026-01-01', 1)"))
        conn.execute(text("INSERT INTO companies (id, name, provider, slug, source, watched) "
                          "VALUES (1, 'Acme', 'smartrecruiters', 'acme', 'user', 1)"))
        conn.execute(text("INSERT INTO board_scans (id, run_id, company_id, started_at, "
                          "finished_at, status, postings_listed, pipeline_scan) VALUES "
                          "(1, 1, 1, '2026-01-01', '2026-01-01', 'complete', 3, 1)"))


def _state(engine: Engine) -> tuple[bool, bool]:
    inspector = inspect(engine)
    columns = {c["name"] for c in inspector.get_columns("board_scans")}
    return "board_windows" in inspector.get_table_names(), "released_after" in columns


def test_a_row_seeded_at_the_prior_revision_reads_unfiltered(tmp_path: Path) -> None:
    db = tmp_path / "step.db"
    engine = create_engine(f"sqlite:///{db}")
    command.upgrade(_cfg(db), BASE)
    _seed(engine)
    assert _state(engine) == (False, False)

    command.upgrade(_cfg(db), HEAD)

    assert _state(engine) == (True, True)
    with engine.connect() as conn:
        row = conn.execute(text("SELECT status, postings_listed, released_after FROM board_scans"))
        assert tuple(row.one()) == ("complete", 3, None)
        fks = inspect(engine).get_foreign_keys("board_windows")
    assert [(fk["referred_table"], fk["constrained_columns"]) for fk in fks] == [
        ("companies", ["company_id"])
    ]


def test_the_upgrade_is_safe_to_retry_and_the_downgrade_keeps_the_scans(tmp_path: Path) -> None:
    db = tmp_path / "down.db"
    engine = create_engine(f"sqlite:///{db}")
    command.upgrade(_cfg(db), HEAD)
    _seed(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO board_windows VALUES (1, 'u', 'k', '2026-01-02', "
                          "'2026-01-01')"))

    command.stamp(_cfg(db), BASE)  # a retry after a half-applied run
    command.upgrade(_cfg(db), HEAD)
    assert _state(engine) == (True, True)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM board_windows")).scalar_one() == 1

    command.downgrade(_cfg(db), BASE)
    assert _state(engine) == (False, False)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM board_scans")).scalar_one() == 1
