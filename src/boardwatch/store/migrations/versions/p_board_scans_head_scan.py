"""`board_scans` gains `head_scan`: the row listed only the board's newest pages (T340 slice 3).

A Workday head scan has no `releasedAfter` bound, so `released_after` (a SmartRecruiters window's
bound) cannot say that its row read a slice. Every reader that tells a full listing from a scoped
one (the sweep decision, coverage, the window watermark) needs it on every status, a `partial` or
`failed` head included, or a head that did not drain reads as a full listing that did not.

Additive: one NOT NULL column with a constant default, so SQLite adds it without rewriting the
table and every existing row reads False, which is what it was. Skipped when present, so a retry
after a half-applied run is safe. Nothing writes True until `head_scan_providers` names Workday.
Downgrade drops the column; the head rows then read as full listings that closed nothing.
"""

import sqlalchemy as sa
from alembic import op

revision = "p_board_scans_head_scan"
down_revision = "p_board_windows"
branch_labels = None
depends_on = None


def _present() -> bool:
    return "head_scan" in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("board_scans")}


def upgrade() -> None:
    if not _present():
        op.execute("ALTER TABLE board_scans ADD COLUMN head_scan BOOLEAN NOT NULL DEFAULT 0")


def downgrade() -> None:
    if _present():
        op.execute("ALTER TABLE board_scans DROP COLUMN head_scan")
