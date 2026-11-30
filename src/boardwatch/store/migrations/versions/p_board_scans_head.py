"""`board_scans.status` gains `head`, and `runs` gains `boards_head` (T340 slice 1, D-721).

A head scan reads a newest-first listing only to its head: it lists real postings and closes
nothing. It is its own status rather than a `partial`, because six nights in seven would otherwise
read as degraded scans. Nothing writes `head` until the head scan is built and armed.

SQLite cannot alter a CHECK in place, so `board_scans` is rebuilt. The new table is created from
the store's OWN current `CREATE TABLE` text with only the status CHECK widened (asserted to occur
once), so the column order, the defaults, the other CHECK and both foreign keys are the store's,
whatever columns later migrations appended. Rows are copied with their ids, and every index the
store has on the table is re-created from its own text. No table references `board_scans`, so
dropping the old one orphans nothing. A store whose CHECK already allows `head` is left alone, so a
retry after a half-applied run is safe. `runs.boards_head` is an additive nullable column.

Downgrade folds `head` rows into `partial` (both list postings and close nothing), and each run's
`boards_head` into its `boards_partial`, and rebuilds with the old CHECK.
"""

import re

import sqlalchemy as sa
from alembic import op

revision = "p_board_scans_head"
down_revision = "p_board_fetch_cost"
branch_labels = None
depends_on = None

OLD_CHECK = "status IN ('complete', 'partial', 'failed', 'unchanged')"
NEW_CHECK = "status IN ('complete', 'partial', 'failed', 'unchanged', 'head')"
_HEADER = re.compile(r'^CREATE TABLE\s+(?:"board_scans"|board_scans)\s*\(')
_TEMP = "board_scans_rebuild"


def _table_sql(bind: sa.Connection) -> str:
    return str(bind.exec_driver_sql(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'board_scans'"
    ).scalar_one())


def _rebuild(old_check: str, new_check: str) -> None:
    bind = op.get_bind()
    ddl = _table_sql(bind)
    if new_check in ddl:
        return
    if ddl.count(old_check) != 1 or not _HEADER.match(ddl):
        raise RuntimeError(f"board_scans is not the shape this migration rebuilds: {ddl!r}")
    indexes = [
        str(sql) for (sql,) in bind.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'board_scans' "
            "AND sql IS NOT NULL"
        )
    ]
    rebuilt = _HEADER.sub(f'CREATE TABLE "{_TEMP}" (', ddl.replace(old_check, new_check), count=1)
    bind.exec_driver_sql(f'DROP TABLE IF EXISTS "{_TEMP}"')
    bind.exec_driver_sql(rebuilt)
    bind.exec_driver_sql(f'INSERT INTO "{_TEMP}" SELECT * FROM board_scans')
    bind.exec_driver_sql("DROP TABLE board_scans")
    bind.exec_driver_sql(f'ALTER TABLE "{_TEMP}" RENAME TO board_scans')
    for sql in indexes:
        bind.exec_driver_sql(sql)


def _runs_columns() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("runs")}


def upgrade() -> None:
    _rebuild(OLD_CHECK, NEW_CHECK)
    if "boards_head" not in _runs_columns():
        op.execute("ALTER TABLE runs ADD COLUMN boards_head INTEGER")


def downgrade() -> None:
    op.execute("UPDATE board_scans SET status = 'partial' WHERE status = 'head'")
    _rebuild(NEW_CHECK, OLD_CHECK)
    if "boards_head" in _runs_columns():
        # The run tallies follow the rows: a head board counts as partial, so the four left
        # still partition `boards_attempted`.
        op.execute(
            "UPDATE runs SET boards_partial = COALESCE(boards_partial, 0) + boards_head "
            "WHERE boards_head > 0"
        )
        op.execute("ALTER TABLE runs DROP COLUMN boards_head")
