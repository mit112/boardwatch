"""T340 slice 1: `board_scans.status` gains `head` by a table rebuild, and `runs` gains `boards_head`.

Stepped from the prior revision with seeded rows, because a rebuild's risk is the rows: every id
and value must survive, both CHECKs and both foreign keys must still hold, and the store's index
must come back.
"""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import IntegrityError

BASE = "p_board_fetch_cost"
HEAD = "p_board_scans_head"
MIGRATIONS = Path("src/boardwatch/store/migrations")


def _cfg(db: Path) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    return cfg


def _seed(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO runs (id, started_at, boards_attempted) VALUES (1, '2026-01-01', 4)"))
        conn.execute(text("INSERT INTO companies (id, name, provider, slug, source, watched) "
                          "VALUES (1, 'Acme', 'workday', 'acme', 'user', 1)"))
        for row_id, status, requests in ((7, "complete", 3), (9, "partial", None),
                                         (12, "unchanged", 1), (40, "failed", 0)):
            conn.execute(text(
                "INSERT INTO board_scans (id, run_id, company_id, started_at, finished_at, status, "
                "postings_listed, pipeline_scan, listing_pages, fetch_requests, request_seconds) "
                "VALUES (:id, 1, 1, '2026-01-01', '2026-01-02', :status, :id, 1, 5, :requests, 1.5)"
            ), {"id": row_id, "status": status, "requests": requests})


def _rows(engine: Engine) -> list[tuple[object, ...]]:
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(text("SELECT * FROM board_scans ORDER BY id"))]


def _insert(engine: Engine, row_id: int, status: str, scan_kind: str = "board") -> None:
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO board_scans (id, run_id, company_id, started_at, finished_at, status, "
            "postings_listed, scan_kind) VALUES (:id, 1, 1, '2026-01-01', '2026-01-01', :status, 0, "
            ":kind)"
        ), {"id": row_id, "status": status, "kind": scan_kind})


def _shape(engine: Engine) -> tuple[object, ...]:
    with engine.connect() as conn:
        return (
            [tuple(r) for r in conn.execute(text("PRAGMA table_info(board_scans)"))],
            sorted(tuple(r) for r in conn.execute(text("PRAGMA foreign_key_list(board_scans)"))),
            sorted(r[0] for r in conn.execute(text(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='board_scans' "
                "AND sql IS NOT NULL"))),
        )


def test_a_seeded_store_keeps_every_row_and_constraint_and_takes_head(tmp_path: Path) -> None:
    db = tmp_path / "step.db"
    engine = create_engine(f"sqlite:///{db}")
    command.upgrade(_cfg(db), BASE)
    _seed(engine)
    before_rows, before_shape = _rows(engine), _shape(engine)
    with pytest.raises(IntegrityError):
        _insert(engine, 50, "head")

    command.upgrade(_cfg(db), HEAD)

    assert _rows(engine) == before_rows  # ids and every value, column for column
    assert _shape(engine) == before_shape  # columns, foreign keys and the index all came back
    assert "ix_board_scans_status_company" in _shape(engine)[2]  # type: ignore[operator]
    _insert(engine, 50, "head")
    with pytest.raises(IntegrityError):
        _insert(engine, 51, "bogus")  # still a closed catalog
    with pytest.raises(IntegrityError):
        _insert(engine, 52, "complete", scan_kind="neither")  # the other CHECK survived
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys=ON"))
        conn.execute(text("UPDATE board_scans SET company_id = 999 WHERE id = 7"))
    with engine.connect() as conn:
        assert conn.execute(text("SELECT boards_head FROM runs")).scalar_one() is None


def test_the_upgrade_is_safe_to_retry_and_the_downgrade_folds_head_into_partial(
    tmp_path: Path,
) -> None:
    db = tmp_path / "down.db"
    engine = create_engine(f"sqlite:///{db}")
    command.upgrade(_cfg(db), HEAD)
    _seed(engine)
    _insert(engine, 50, "head")
    with engine.begin() as conn:
        conn.execute(text("UPDATE runs SET boards_partial = 1, boards_head = 1"))

    command.stamp(_cfg(db), BASE)  # a retry after a half-applied run
    command.upgrade(_cfg(db), HEAD)
    assert len(_rows(engine)) == 5

    command.downgrade(_cfg(db), BASE)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT status FROM board_scans WHERE id = 50")).scalar_one() == "partial"
        # the run's tally follows its rows, so the four buckets still sum to what was attempted
        assert conn.execute(text("SELECT boards_partial FROM runs")).scalar_one() == 2
        assert "boards_head" not in [r[1] for r in conn.execute(text("PRAGMA table_info(runs)"))]
    with pytest.raises(IntegrityError):
        _insert(engine, 60, "head")
    assert len(_rows(engine)) == 5
