"""Per-lead freshness cues (T402, D-745): facts shown on the lead, never ranking or verdict input.

Three cues, each read from what the store already holds:

- **Employer date reset** (open-jobs' "re-stamped" grade): the posting's `posted_at` is more than
  `RESTAMP_SLACK` after boardwatch first saw it, so the employer's date is newer than the first
  sighting. Computed only for `PUBLISHED_DATE_PROVIDERS`, whose date is a publish date. On a
  provider whose date moves with every edit, a newer date says only that the posting was edited.
- **Reopened:** the posting's `reopened` events.
- **Re-posted under a new id:** an earlier posting on the same board (`company_id`) with the same
  stored `normalized_title`, exactly, closed now and last seen before this one was first seen, so
  the two were never listed together. Its `last_seen_at` says that, not its `closed_at`: a board
  closes a posting only after two missed scans (`scan.apply.CLOSE_AFTER_MISSES`), so an instant
  swap closes the old id a scan AFTER the new one appears. The `last_seen_at` alone cannot carry
  that conclusion, though: a partial scan that saved the new posting but failed to parse the older
  one, or a failed scan followed by a lane hit that saved only the new one, leaves the older
  posting's `last_seen_at` stale while both were listed (T402). So the note also needs a
  whole-board scan of the board — `scan_kind = 'board'`, `status = 'complete'` — that started
  strictly after the earlier posting was last seen and no later than this one was first seen: a
  scan that listed the board without it. Both of career-ops `detect-reposts.mjs`'s rules hold: the
  two first sightings are at least `REPOST_MIN_SPAN` apart (siblings from one sweep are parallel
  openings), and a title is matched by identity, never by similarity (per-city variants are
  different openings). The last sighting is within `REPOST_WINDOW` of this posting's first
  sighting. The date named is the earlier one's close. Not computed on `LISTED_WITHOUT_REFRESH`
  boards, where `last_seen_at` lags, nor (the caller's filter) on a board nothing enumerates,
  where absence from a search is not a posting gone.

Stored instants mix naive-UTC and offset-carrying text, so every comparison here is made in Python
on `to_naive_utc` values; no SQL compares a raw timestamp.

Read-only. The `posting_events` table has no `posting_id` index, so the reopen counts are one pass
over the table (on the 2.1M-row live table, 2026-12-05: 0.6 s the first time, 0.07 s warm).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import Connection, func, or_, select

from boardwatch.core.clock import to_naive_utc
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.tables import board_scans, posting_events, postings

#: The providers whose `posted_at` is a publish date, so a newer one is a reset (D-745). Measured on
#: the live store on 2026-12-05: on Workday, Oracle HCM, Eightfold, Phenom and LinkedIn, 99-100% of
#: postings with a body revision also have a date after their first sighting, so their date moves
#: with an edit. These seven have revisions without that (0-20%). A provider not listed (also one
#: with no date, or with too few revisions to tell) gets no cue.
PUBLISHED_DATE_PROVIDERS = frozenset(
    {"amazon", "ashby", "greenhouse", "indeed", "jibe", "lever", "workable"}
)

#: How far the employer's date may sit after the first sighting before it reads as a reset. One day
#: absorbs a date-only field and the gap between a board's publish and the next scan.
RESTAMP_SLACK = timedelta(days=1)
#: The providers that list a known posting without fetching it again (they pass `listed_ids`). The
#: scan resets such a posting's miss counter but leaves its `last_seen_at` at its last fetch
#: (`scan.apply._reset_listed_but_unrefreshed`), so it cannot say when the posting was last listed:
#: on 2026-12-05, 97-99% of their open postings had a `last_seen_at` over 3 days old. No repost cue
#: on these boards. A test derives this set from the provider sources. Ashby is not in it:
#: only a board read through its hosted page does so (T455), and `_whole_board_evidence` drops those
#: scans.
LISTED_WITHOUT_REFRESH = frozenset(
    {"apple", "eightfold", "oraclehcm", "phenom", "smartrecruiters", "workday"}
)
#: The least time between the two first sightings for a repost: one sweep's siblings are parallel
#: openings, not a repost.
REPOST_MIN_SPAN = timedelta(days=7)
#: How long after an earlier posting was last seen a new one with its title still reads as its
#: repost.
REPOST_WINDOW = timedelta(days=90)


def restamped_days(provider: str, posted_at: datetime | None, first_seen: datetime) -> int | None:
    """Whole days the first sighting precedes the employer's date, when that is a reset; else None.

    None when the provider's date is not a publish date, when there is no date, or when the date is
    within `RESTAMP_SLACK` of the first sighting."""
    if provider not in PUBLISHED_DATE_PROVIDERS or posted_at is None:
        return None
    gap = to_naive_utc(posted_at) - to_naive_utc(first_seen)
    return gap.days if gap > RESTAMP_SLACK else None


def reopen_counts(conn: Connection, posting_ids: Iterable[int]) -> dict[int, int]:
    """posting id -> its `reopened` events, for the ids asked; an id never reopened is absent."""
    wanted = set(posting_ids)
    if not wanted:
        return {}
    counts = conn.execute(
        select(posting_events.c.posting_id, func.count())
        .where(posting_events.c.kind == "reopened")
        .group_by(posting_events.c.posting_id)
    )
    return {int(pid): int(n) for pid, n in counts if int(pid) in wanted}


@dataclass(frozen=True)
class RepostProbe:
    """What one lead's repost check needs: its posting, board, stored title and first sighting."""

    posting_id: int
    company_id: int
    provider: str
    normalized_title: str
    first_seen: datetime


def _whole_board_evidence(conn: Connection, companies: list[int]) -> dict[int, list[datetime]]:
    """company id -> the starts of its whole-board (`scan_kind = 'board'`, `status = 'complete'`)
    scans, naive UTC. One extra read for every lead asked in `earlier_closures`, chunked by
    company like that read; an unstated or post-hoc scan is never evidence. Nor is one that listed
    more jobs than it read: a job it skipped kept its old `last_seen_at` while listed (T455)."""
    scans: dict[int, list[datetime]] = {}
    for chunk in id_chunks(companies):
        rows = conn.execute(
            select(board_scans.c.company_id, board_scans.c.started_at).where(
                board_scans.c.status == "complete",
                board_scans.c.scan_kind == "board",
                or_(
                    board_scans.c.board_enumerated.is_(None),
                    board_scans.c.postings_listed >= board_scans.c.board_enumerated,
                ),
                board_scans.c.company_id.in_(chunk),
            )
        )
        for row in rows:
            scans.setdefault(int(row.company_id), []).append(to_naive_utc(row.started_at))
    return scans


def earlier_closures(conn: Connection, leads: Iterable[RepostProbe]) -> dict[int, datetime]:
    """posting id -> when the earlier posting it re-posts closed (naive UTC); of several, the one
    closed most recently.

    A lead with no such posting is absent. One read for every lead asked: the closed postings on
    their boards whose stored title is one of theirs, and one for the whole-board scans that
    evidence the earlier one was absent (see the module docstring)."""
    by_key: dict[tuple[int, str], list[RepostProbe]] = {}
    for lead in leads:
        # a row built without a title matches nothing; a lagging `last_seen_at` decides nothing
        if lead.normalized_title and lead.provider not in LISTED_WITHOUT_REFRESH:
            by_key.setdefault((lead.company_id, lead.normalized_title), []).append(lead)
    if not by_key:
        return {}
    companies = sorted({company for company, _title in by_key})
    scans = _whole_board_evidence(conn, companies)
    found: dict[int, datetime] = {}
    for chunk in id_chunks(companies):
        rows = conn.execute(
            select(
                postings.c.company_id,
                postings.c.normalized_title,
                postings.c.first_seen_at,
                postings.c.last_seen_at,
                postings.c.closed_at,
            ).where(
                postings.c.status == "closed",
                postings.c.closed_at.is_not(None),
                postings.c.company_id.in_(chunk),
            )
        )
        for row in rows:
            for lead in by_key.get((int(row.company_id), str(row.normalized_title)), []):
                closed = _reposted_after(
                    lead,
                    row.first_seen_at,
                    row.last_seen_at,
                    row.closed_at,
                    scans.get(int(row.company_id), []),
                )
                if closed is not None and closed > found.get(lead.posting_id, datetime.min):
                    found[lead.posting_id] = closed
    return found


def _reposted_after(
    lead: RepostProbe,
    earlier_seen: datetime,
    earlier_last: datetime,
    earlier_closed: datetime,
    evidence: Iterable[datetime],
) -> datetime | None:
    """The earlier posting's close when `lead` re-posts it, else None. The lead itself never
    qualifies: it was last seen no earlier than it was first seen. `evidence` is the starts of
    the company's whole-board scans (`_whole_board_evidence`): one must start strictly after
    the earlier posting was last seen and no later than `lead` was first seen."""
    seen = to_naive_utc(lead.first_seen)
    last = to_naive_utc(earlier_last)
    if last >= seen or seen - last > REPOST_WINDOW:
        return None
    if seen - to_naive_utc(earlier_seen) < REPOST_MIN_SPAN:
        return None
    if not any(last < started <= seen for started in evidence):
        return None
    return to_naive_utc(earlier_closed)
