"""`companies` gains `removed_at`: when a person took a board off (T524).

`companies remove` left only `watched = 0`, which is also what a board nobody ever watched
carries, so a lane that found a job on a removed board turned it on again.

Additive: one nullable column, no default, no rebuild, no backfill. NULL means "no removal on
record", which is all an existing row can say. ALTER TABLE ADD COLUMN is not idempotent in
SQLite, so a retry after a half-applied run is guarded by checking the table first. Downgrade
uses native DROP COLUMN (SQLite >= 3.35), the run_attribution precedent.
"""

import sqlalchemy as sa
from alembic import op

revision = "p_companies_removed_at"
down_revision = "p_pending_details"
branch_labels = None
depends_on = None


def _has_column() -> bool:
    cols = sa.inspect(op.get_bind()).get_columns("companies")
    return any(c["name"] == "removed_at" for c in cols)


def upgrade() -> None:
    if not _has_column():
        op.execute("ALTER TABLE companies ADD COLUMN removed_at DATETIME")


def downgrade() -> None:
    if _has_column():
        op.execute("ALTER TABLE companies DROP COLUMN removed_at")
