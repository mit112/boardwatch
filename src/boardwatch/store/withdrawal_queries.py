"""Withdrawals, with their reasons (T311).

One row per application that moved to `withdrawn`, from its NEWEST such event: an application
declined, then applied to and withdrawn again, is shown by the withdrawal that stands. A
`withdrawn -> withdrawn` event is a repeat, not a withdrawal. An Undo (`detail_json.revert`)
cancels the withdrawal it undoes, read the way `reports.outcomes.cycle` reads a ledger, so a
reverted withdrawal does not stand and its cycle keeps the original submission; a genuine
reapply (no `revert`) starts a new cycle. Two kinds, kept apart: `after_applying` (it left a
status that means it was sent, `APPLIED_STATUSES`) and `before_applying` (recorded as withdrawn
without being sent, such as a pre-flight decline). Days to withdraw is defined for the first
kind only, and only when the applied date is known: an import that gave no date carries the
import time, not when it was sent. Events are ordered in Python, since `occurred_at` mixes
naive-UTC and offset-carrying text. Read-only; a few hundred rows at most.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Connection, select

from boardwatch.reports.outcomes import Event as OutcomeEvent
from boardwatch.reports.outcomes import cycle
from boardwatch.store.applications import APPLIED_STATUSES
from boardwatch.store.delivery_queries import applied_rows
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.tables import application_events, applications


def _naive(stamp: datetime) -> datetime:
    return stamp if stamp.tzinfo is None else stamp.astimezone(UTC).replace(tzinfo=None)


def _submitted_on(kept_rows: list[Any], meta: Any) -> datetime | None:
    """When the standing withdrawal's cycle was applied to.

    The cycle's entry: created in a submitted status, or moved into one from outside the set.
    Unknown for an undated import, whose created event carries the import time rather than when
    it was sent. A cycle whose entry never entered a submitted status (rows written before
    events) falls back to `submitted_at`.
    """
    if not kept_rows:
        return None
    entry = kept_rows[0]
    if (
        entry.event_type == "created"
        and entry.source == "import"
        and _naive(entry.occurred_at) == _naive(meta.created_at)
    ):
        return None
    if entry.to_status in APPLIED_STATUSES and (
        entry.event_type == "created" or entry.from_status not in APPLIED_STATUSES
    ):
        return _naive(entry.occurred_at)
    return _naive(meta.submitted_at) if meta.submitted_at is not None else None


def withdrawals(conn: Connection) -> dict[str, Any]:
    # Every application that ever withdrew; whether its withdrawal still stands is read from its
    # whole ledger below. A repeat on an application already withdrawn is not a withdrawal.
    meta: dict[int, Any] = {}
    for c in conn.execute(
        select(
            application_events.c.application_id,
            applications.c.job_id,
            applications.c.created_at,
            applications.c.submitted_at,
        )
        .join(applications, application_events.c.application_id == applications.c.id)
        .where(
            application_events.c.to_status == "withdrawn",
            # A repeat on an application already withdrawn is not a withdrawal.
            application_events.c.from_status.is_distinct_from("withdrawn"),
        )
    ):
        meta[int(c.application_id)] = c
    if not meta:
        return {"withdrawals": []}

    history: dict[int, list[Any]] = {}
    for chunk in id_chunks(sorted(meta)):
        for r in conn.execute(
            select(
                application_events.c.id,
                application_events.c.application_id,
                application_events.c.event_type,
                application_events.c.from_status,
                application_events.c.to_status,
                application_events.c.occurred_at,
                application_events.c.recorded_at,
                application_events.c.source,
                application_events.c.note,
                application_events.c.detail_json,
            )
            .where(application_events.c.application_id.in_(chunk))
            .order_by(application_events.c.id)
        ):
            history.setdefault(int(r.application_id), []).append(r)

    # The standing withdrawal per application, and when its cycle was applied to: `cycle` reads
    # the ledger in id order, a revert dropping the change it undoes (and never starting a
    # cycle), a genuine move into a submitted status starting one. The newest withdrawal it
    # keeps stands; none kept, the withdrawal was undone and nothing is shown.
    standing: dict[int, Any] = {}
    since_of: dict[int, datetime | None] = {}
    for app_id, rows in history.items():
        events = tuple(
            OutcomeEvent(
                r.to_status,
                _naive(r.occurred_at),
                _naive(r.recorded_at),
                event_type=str(r.event_type),
                from_status=r.from_status,
                source=r.source,
                revert=isinstance(r.detail_json, dict) and r.detail_json.get("revert") is True,
            )
            for r in rows
        )
        kept = {id(e) for e in cycle(events)}
        kept_rows = [r for r, e in zip(rows, events, strict=True) if id(e) in kept]
        withdrawal = next(
            (
                r
                for r in reversed(kept_rows)
                if r.to_status == "withdrawn" and r.from_status != "withdrawn"
            ),
            None,
        )
        if withdrawal is None:
            continue
        standing[app_id] = withdrawal
        since_of[app_id] = (
            _submitted_on(kept_rows, meta[app_id])
            if withdrawal.from_status in APPLIED_STATUSES
            else None
        )

    if not standing:
        return {"withdrawals": []}

    # Named by the SAME posting the Applied page shows for that application (`applied_rows`:
    # the posting the application names, else the delivered one, else a fallback), so the panel
    # and the row above it never disagree.
    label: dict[int, tuple[int | None, str | None, str | None]] = {
        row.application_id: (row.posting_id, row.title, row.company) for row in applied_rows(conn)
    }

    out = []
    ordered = sorted(
        standing.items(), key=lambda kv: (_naive(kv[1].occurred_at), kv[1].id), reverse=True
    )
    for app_id, e in ordered:
        after = e.from_status in APPLIED_STATUSES
        since = since_of[app_id]
        named = label.get(app_id)
        out.append(
            {
                "application_id": app_id,
                "kind": "after_applying" if after else "before_applying",
                "withdrawn_at": _naive(e.occurred_at).replace(tzinfo=UTC).isoformat(),
                "days_after_applying": (
                    round((_naive(e.occurred_at) - since).total_seconds() / 86_400, 2)
                    if since is not None
                    else None
                ),
                "note": e.note,
                "job_id": int(meta[app_id].job_id),
                "posting_id": None if named is None else named[0],
                "title": None if named is None else named[1],
                "company": None if named is None else named[2],
            }
        )
    return {"withdrawals": out}
