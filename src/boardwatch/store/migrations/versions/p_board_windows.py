"""`board_windows`, each armed board's drained-listing watermark, and `board_scans.released_after`
(T340 slice 2, T348, D-721).

A SmartRecruiters window lists only what was released after a bound, so where the next window
starts is new state: it cannot be read back from `board_scans`, whose `started_at` is the apply's
and whose `complete` includes guarded empty answers. The row is written in the apply's own
transaction, only for a listing that drained. `board_scans.released_after` records the bound a row's
listing was filtered on (NULL for an unfiltered listing), whatever its status.

Additive: one CREATE TABLE with one FK to `companies` and nothing referencing it, and one nullable
column, so no rebuild and no backfill. Both steps are skipped when already present, so a retry after
a half-applied run is safe. Nothing writes either until `head_scan_providers` names a provider.
Downgrade drops both; the window rows are then gone and each armed board lists in full once.
"""

import sqlalchemy as sa
from alembic import op

revision = "p_board_windows"
down_revision = "p_board_scans_head"
branch_labels = None
depends_on = None


def _inspector() -> sa.Inspector:
    return sa.inspect(op.get_bind())


def upgrade() -> None:
    inspector = _inspector()
    if "board_windows" not in inspector.get_table_names():
        op.create_table(
            "board_windows",
            sa.Column("company_id", sa.Integer(), nullable=False),
            sa.Column("board_url", sa.Text(), nullable=False),
            sa.Column("gate_key", sa.Text(), nullable=False),
            sa.Column("released_through", sa.DateTime(), nullable=False),
            sa.Column("swept_through", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("company_id", name=op.f("pk_board_windows")),
            sa.ForeignKeyConstraint(
                ["company_id"], ["companies.id"],
                name=op.f("fk_board_windows_company_id_companies"),
            ),
        )
    if "released_after" not in {c["name"] for c in inspector.get_columns("board_scans")}:
        op.execute("ALTER TABLE board_scans ADD COLUMN released_after DATETIME")


def downgrade() -> None:
    inspector = _inspector()
    if "released_after" in {c["name"] for c in inspector.get_columns("board_scans")}:
        op.execute("ALTER TABLE board_scans DROP COLUMN released_after")
    if "board_windows" in inspector.get_table_names():
        op.drop_table("board_windows")
