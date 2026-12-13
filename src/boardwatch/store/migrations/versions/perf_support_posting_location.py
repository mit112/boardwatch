"""Index the support rows that name a posting's countries: `eligibility_support(requirement_id)
WHERE support_kind = 'posting_location'`.

Pure performance; no schema semantics change and no backfill (no row has the kind before the engine
that writes it). Every eligibility preflight reads these rows to find a posting that moved country
since its verdict (`eligibility.posting_country`). Reaching the same postings from the open postings took
50 to 61 s on the live store (2026-12-12, 30,814 sponsorship refusals on 725k open postings).

Creating an index is safe to re-run against any store: it derives entirely from existing rows. It
reads the whole table once to build.
"""

import sqlalchemy as sa
from alembic import op

revision = "perf_support_posting_location"
down_revision = "p_board_scans_head_scan"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_eligibility_support_posting_location",
        "eligibility_support",
        ["requirement_id"],
        sqlite_where=sa.text("support_kind = 'posting_location'"),
    )


def downgrade() -> None:
    op.drop_index("ix_eligibility_support_posting_location", table_name="eligibility_support")
