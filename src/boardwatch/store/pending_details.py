"""The pending-detail records (T354): a listing row whose detail has not landed.

One row per `(company_id, provider_posting_id)`, holding the listing row as served beside the
counters its retry needs. It is deliberately NOT a `postings` row — nothing in ranking,
eligibility or delivery can see it, so nothing scores a posting with no evidence.

The drain is designed with the quarantine, on both sides of the gate: a failed or deferred
detail writes (or refreshes) the record here, inside the board's own apply transaction; the
coordinator hands the board's records to the provider in `BoardRequest.pending_details`, and
the provider retries them by direct detail read after its own new rows, under its cooldown and
age bound; the record drops when the detail answers gone, the bound runs out, or a full sweep
no longer lists the id (`scan.apply._reconcile_pending`). Deletes are real: a pending record
is transient acquisition state, and its absence is the drain's answer.
"""

from __future__ import annotations

from sqlalchemy import Connection, Engine, delete, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from boardwatch.core.models import PendingDetail, PendingDetailOutcome
from boardwatch.store.tables import pending_details


def load_pending_details(engine: Engine, company_id: int) -> tuple[PendingDetail, ...]:
    """One board's pending records, oldest first-sighting first (the retry's fair order)."""
    with engine.connect() as conn:
        rows = conn.execute(
            select(pending_details)
            .where(pending_details.c.company_id == company_id)
            .order_by(pending_details.c.first_seen_at, pending_details.c.provider_posting_id)
        ).all()
    return tuple(
        PendingDetail(
            provider_posting_id=str(row.provider_posting_id),
            listing=dict(row.listing_json or {}),
            kind=row.kind,
            first_seen_at=row.first_seen_at,
            last_seen_at=row.last_seen_at,
            failed_nights=int(row.failed_nights),
            last_tried_at=row.last_tried_at,
            last_status=row.last_status,
        )
        for row in rows
    )


def count_pending_records(engine: Engine) -> int:
    """The open pending-detail records in the store, T354e's funnel figure.

    Counted from the TABLE, not from the run's own outcomes — the different
    path the count-discipline asks for: `open` is what the row set actually
    holds after the scan reconciled into it, not the arithmetic of what the
    scan says it did."""
    with engine.connect() as conn:
        return int(
            conn.execute(select(func.count()).select_from(pending_details)).scalar_one()
        )


def reconcile_pending(
    conn: Connection, company_id: int, outcomes: tuple[PendingDetailOutcome, ...]
) -> None:
    """Write one scan's pending outcomes into the table, inside the board's transaction.

    `failed`/`deferred` upsert (the record keeps its FIRST sighting; the listing row, last
    sighting and counters move to the latest); `healed`/`gone`/`expired`/`dropped` delete.
    The store never learns what a detail URL is: the provider reports the disposition and
    the typed status, so a 404 and a 500 are told apart by type, never by message.
    """
    for outcome in outcomes:
        if outcome.disposition in ("healed", "gone", "expired", "dropped"):
            conn.execute(
                delete(pending_details).where(
                    pending_details.c.company_id == company_id,
                    pending_details.c.provider_posting_id == outcome.provider_posting_id,
                )
            )
            continue
        stmt = sqlite_insert(pending_details).values(
            company_id=company_id,
            provider_posting_id=outcome.provider_posting_id,
            listing_json=outcome.listing,
            kind=outcome.kind,
            first_seen_at=outcome.first_seen_at,
            last_seen_at=outcome.last_seen_at,
            failed_nights=outcome.failed_nights,
            last_tried_at=outcome.last_tried_at,
            last_status=outcome.last_status,
        )
        conn.execute(
            stmt.on_conflict_do_update(
                index_elements=[
                    pending_details.c.company_id,
                    pending_details.c.provider_posting_id,
                ],
                set_={
                    "listing_json": stmt.excluded.listing_json,
                    "kind": stmt.excluded.kind,
                    "last_seen_at": stmt.excluded.last_seen_at,
                    "failed_nights": stmt.excluded.failed_nights,
                    "last_tried_at": stmt.excluded.last_tried_at,
                    "last_status": stmt.excluded.last_status,
                },
            )
        )


def drop_pending_not_listed(
    conn: Connection, company_id: int, listed_ids: frozenset[str]
) -> None:
    """The full-sweep drain (T354): a record whose id a COMPLETE listing did not list is
    gone with the requisition — the listing is the authority, so the record never outlives
    it. Called only for `complete` snapshots by `scan.apply`; a partial or head listing
    that never read the row's page can drop nothing."""
    rows = conn.execute(
        select(pending_details.c.provider_posting_id).where(
            pending_details.c.company_id == company_id
        )
    ).scalars()
    for pid in [str(p) for p in rows]:
        if pid not in listed_ids:
            conn.execute(
                delete(pending_details).where(
                    pending_details.c.company_id == company_id,
                    pending_details.c.provider_posting_id == pid,
                )
            )
