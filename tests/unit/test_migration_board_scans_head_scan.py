"""T340 slice 3: `board_scans` gains `head_scan`.

Stepped from the prior revision with a seeded scan row (a down/up round trip would drop the column
and prove nothing about the old rows). A retry on an already-migrated store must not fail, and the
downgrade keeps every scan row.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, inspect, text

BASE = "p_board_windows"
HEAD = "p_board_scans_head_scan"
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
                          "VALUES (1, 'Acme', 'workday', 'acme', 'user', 1)"))
        conn.execute(text("INSERT INTO board_scans (id, run_id, company_id, started_at, "
                          "finished_at, status, postings_listed, pipeline_scan) VALUES "
                          "(1, 1, 1, '2026-01-01', '2026-01-01', 'partial', 3, 1)"))


def _has_column(engine: Engine) -> bool:
    return "head_scan" in {c["name"] for c in inspect(engine).get_columns("board_scans")}


def test_a_row_seeded_at_the_prior_revision_reads_as_no_head_scan(tmp_path: Path) -> None:
    db = tmp_path / "step.db"
    engine = create_engine(f"sqlite:///{db}")
    command.upgrade(_cfg(db), BASE)
    _seed(engine)
    assert not _has_column(engine)

    command.upgrade(_cfg(db), HEAD)

    with engine.connect() as conn:
        row = conn.execute(text("SELECT status, postings_listed, head_scan FROM board_scans"))
        assert tuple(row.one()) == ("partial", 3, 0)
        # A row written without the column, as every writer outside the scan does, reads False.
        conn.execute(text("INSERT INTO board_scans (id, run_id, company_id, started_at, "
                          "finished_at, status, postings_listed) VALUES "
                          "(2, 1, 1, '2026-01-02', '2026-01-02', 'complete', 1)"))
        assert conn.execute(text("SELECT head_scan FROM board_scans WHERE id = 2")).scalar_one() == 0


def test_the_upgrade_is_safe_to_retry_and_the_downgrade_keeps_the_scans(tmp_path: Path) -> None:
    db = tmp_path / "down.db"
    engine = create_engine(f"sqlite:///{db}")
    command.upgrade(_cfg(db), HEAD)
    _seed(engine)

    command.stamp(_cfg(db), BASE)  # a retry after a half-applied run
    command.upgrade(_cfg(db), HEAD)
    assert _has_column(engine)

    command.downgrade(_cfg(db), BASE)
    assert not _has_column(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM board_scans")).scalar_one() == 1
