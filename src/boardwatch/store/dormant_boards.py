"""T452: leads whose employer's board stopped posting long ago.

A board nobody looks after keeps serving its old jobs as open. On 2026-12-21, 59 of the last 1,400
slate places had gone to jobs dated 2013 to 2020, every one of them on a board with nothing newer.

**The board's age, and not the job's.** An employer that is still hiring can keep one job open for
years: in the same 1,400 places, the ten jobs checked from before 2025 on a board that still posts
were all open (one dated 2014, on a board with 187 jobs from the last year). So an old date alone
holds nothing.

A lead is held when all of this is true:

* its own date is past the limit. A missing or unreadable date never holds a lead;
* its board is watched, so the scan reads all of it. What an aggregator lane happened to find of an
  employer says nothing about what else that employer posts;
* the board's last complete scan, and every scan since, passed over no job it listed. The listing
  gate passes over jobs the ranker would veto, and a new one among them is a board in use that the
  store cannot show;
* nothing on the board, open or closed, was posted since the limit, or changed since then by the
  provider's own changed date (some providers give none);
* the board gained no job lately. One board stamps 2018 on every job it posts, and its new jobs are
  the only thing that shows it. A job counts as gained only if it came `ARRIVAL_DAYS` after the
  first complete scan, and only for `ARRIVAL_DAYS`: a profile change can make the listing gate
  store old jobs it had passed over, and those must not wake the board for good.

It holds, and never decides: there is no verdict and nothing is stored. **The drain is that every
read asks again**, so a held lead comes back by itself when its board posts, changes or gains a job.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import Connection, case, func, select

from boardwatch.core.clock import to_naive_utc
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.tables import board_scans, companies, postings

#: How long a job that newly appeared on a board shows the board is in use, and how long after the
#: first complete scan of a board a job must appear to count as new. See the module docstring.
ARRIVAL_DAYS = 60


def dormant_board_posting_ids(
    conn: Connection, posting_ids: Collection[int], *, days: int, now: datetime
) -> set[int]:
    """Which of `posting_ids` are old jobs on a watched board with no sign of use for `days`."""
    limit = now - timedelta(days=days)
    company_of: dict[int, int] = {}
    for chunk in id_chunks(sorted(posting_ids)):
        for row in conn.execute(
            select(postings.c.id, postings.c.company_id)
            .join(companies, postings.c.company_id == companies.c.id)
            .where(
                postings.c.id.in_(chunk),
                postings.c.posted_at < limit,
                companies.c.watched.is_(True),
            )
        ):
            company_of[int(row.id)] = int(row.company_id)
    first_read = _wholly_stored_boards(conn, set(company_of.values()))
    dormant: set[int] = set()
    for chunk in id_chunks(sorted(first_read)):
        for board in conn.execute(
            select(
                postings.c.company_id,
                func.max(postings.c.posted_at).label("posted"),
                func.max(postings.c.updated_at).label("changed"),
                func.max(postings.c.first_seen_at).label("gained"),
            )
            .where(postings.c.company_id.in_(chunk))
            .group_by(postings.c.company_id)
        ):
            arrival = timedelta(days=ARRIVAL_DAYS)
            in_use = (
                to_naive_utc(board.posted) >= limit
                or (board.changed is not None and to_naive_utc(board.changed) >= limit)
                or (
                    board.gained > first_read[int(board.company_id)] + arrival
                    and board.gained >= now - arrival
                )
            )
            if not in_use:
                dormant.add(int(board.company_id))
    return {posting_id for posting_id, company in company_of.items() if company in dormant}


def _wholly_stored_boards(conn: Connection, company_ids: Collection[int]) -> dict[int, datetime]:
    """company id -> when its first complete scan began, for each board where neither the LAST
    complete scan nor any scan after it passed over a listing.

    A board never read completely is absent: its silence is not evidence. An empty answer the scan
    did not believe (`empty_guarded`) is recorded as complete, and it read nothing."""
    read_whole = (board_scans.c.status == "complete") & board_scans.c.empty_guarded.is_not(True)
    began: dict[int, datetime] = {}
    company_of: dict[int, int] = {}
    for chunk in id_chunks(sorted(company_ids)):
        for row in conn.execute(
            select(
                board_scans.c.company_id,
                func.min(case((read_whole, board_scans.c.started_at))).label("first"),
                func.max(case((read_whole, board_scans.c.id))).label("last"),
                func.max(case((board_scans.c.listing_gated > 0, board_scans.c.id))).label("gated"),
            )
            .where(
                board_scans.c.company_id.in_(chunk),
                board_scans.c.status.in_(("complete", "partial", "head")),
                board_scans.c.scan_kind == "board",
            )
            .group_by(board_scans.c.company_id)
        ):
            if row.last is not None and (row.gated is None or row.gated < row.last):
                began[int(row.company_id)] = row.first
                company_of[int(row.last)] = int(row.company_id)
    whole: dict[int, datetime] = {}
    for scan_ids in id_chunks(sorted(company_of)):
        # A NULL count was not measured, so it is not a zero.
        for scan_id in conn.execute(
            select(board_scans.c.id).where(
                board_scans.c.id.in_(scan_ids), board_scans.c.listing_gated == 0
            )
        ).scalars():
            whole[company_of[int(scan_id)]] = began[company_of[int(scan_id)]]
    return whole
