"""`pending_details` — a listing row whose detail read has not landed (T354).

One row per `(company_id, provider_posting_id)`: the listing row as served, the kind of the
outcome that left it pending (`failed` or `deferred`), the LISTING sightings (`first_seen_at`,
`last_seen_at` — never detail-read times), the failed-night count and the last try's typed
status. Not a `postings` row: ranking, eligibility and delivery never see a posting with no
evidence. The drain is designed with the quarantine: a retry rides on the board's own scan
after its new rows, and the record drops when the detail answers gone, when the 14-day age
bound runs out, or when a full sweep no longer lists the id.

Additive only: one CREATE TABLE with one FK to `companies` and nothing referencing it, so no
rebuild and no backfill. Both steps are skipped when already present, so a retry after a
half-applied run is safe. Downgrade drops the table; pending rows are then gone and their
postings reappear as unknown rows on the next listing.
"""

import sqlalchemy as sa
from alembic import op

revision = "p_pending_details"
down_revision = "perf_support_posting_location"
branch_labels = None
depends_on = None


def _inspector() -> sa.Inspector:
    return sa.inspect(op.get_bind())


def upgrade() -> None:
    inspector = _inspector()
    if "pending_details" not in inspector.get_table_names():
        op.create_table(
            "pending_details",
            sa.Column("company_id", sa.Integer(), nullable=False),
            sa.Column("provider_posting_id", sa.Text(), nullable=False),
            sa.Column("listing_json", sa.JSON(), nullable=False),
            sa.Column("kind", sa.Text(), nullable=False),
            sa.Column("first_seen_at", sa.DateTime(), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(), nullable=False),
            sa.Column("failed_nights", sa.Integer(), nullable=False),
            sa.Column("last_tried_at", sa.DateTime(), nullable=True),
            sa.Column("last_status", sa.Integer(), nullable=True),
            sa.PrimaryKeyConstraint(
                "company_id", "provider_posting_id", name=op.f("pk_pending_details")
            ),
            sa.ForeignKeyConstraint(
                ["company_id"], ["companies.id"],
                name=op.f("fk_pending_details_company_id_companies"),
            ),
            sa.CheckConstraint(
                "kind IN ('failed', 'deferred')", name=op.f("ck_pending_details_kind_enum")
            ),
        )
    # The index is created separately from the table (T354 review): an interrupted
    # upgrade after CREATE TABLE must still get it on retry, so its presence is
    # checked on every run — never assumed from the table's.
    indexes = {idx["name"] for idx in inspector.get_indexes("pending_details")}
    if "ix_pending_details_company" not in indexes:
        op.create_index(
            "ix_pending_details_company", "pending_details", ["company_id"],
            unique=False,
        )


def downgrade() -> None:
    inspector = _inspector()
    if "pending_details" in inspector.get_table_names():
        op.drop_index("ix_pending_details_company", table_name="pending_details")
        op.drop_table("pending_details")
