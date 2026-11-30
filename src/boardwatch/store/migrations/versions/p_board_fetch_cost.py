"""`board_scans` gains T343's per-board fetch cost: `fetch_requests`, `request_seconds`, `detail_fetches`.

Each board's requests are counted on its `BoardClock` (`core/politeness.py`), the same way
`HostCost` counts its host's, so a scan change can be measured per board and not only per provider
or host. `request_seconds` is the time inside the send, never the pacing sleep or the wait for the
host's lock.

Additive: three nullable columns, no default, no rebuild, no backfill. NULL means the board did not
run through the worker seam (a lane's row, a cap-failed board whose thread never ended), or the row
predates the columns. Retry-safe and downgraded with native DROP COLUMN, as `p_head_shadow`.
"""

import sqlalchemy as sa
from alembic import op

revision = "p_board_fetch_cost"
down_revision = "perf_eligibility_evaluations_llm"
branch_labels = None
depends_on = None

_COLUMNS = (("fetch_requests", "INTEGER"), ("request_seconds", "FLOAT"), ("detail_fetches", "INTEGER"))


def _present() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("board_scans")}


def upgrade() -> None:
    present = _present()
    for name, kind in _COLUMNS:
        if name not in present:
            op.execute(f"ALTER TABLE board_scans ADD COLUMN {name} {kind}")


def downgrade() -> None:
    present = _present()
    for name, _ in _COLUMNS:
        if name in present:
            op.execute(f"ALTER TABLE board_scans DROP COLUMN {name}")
