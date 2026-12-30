"""T451: which standing leads are past their employer's stated application limit, and how many
places each limit has left. `rank/application_limit.py` reads the sentence and does the counting.

**Who holds a place, in this order.** An application to a job that states a limit, inside the
limit's window; then the leads on the Apply list in the page's own order, best first. The rest are
held in review as `application_limit_reached`. A lead held for any other reason, closed, skipped,
reported, owner-held or filed as a copy holds no place.

A lead on the apply-by-hand list neither holds a place nor is held. That list is where leads are
sent in bulk because of their site, not a choice between them: on 2026-12-21 it had 29 open
TikTok and ByteDance graduate jobs, which would have used a limit of two and left none to apply to.

**A cap the owner's file states (T563)** binds every lead of its group, whether or not the ad
states a limit, and counts every application to the group that has no recorded end. A lead is kept
only when its ad's limit and the cap both have a place.

**An application to a job that states NO limit uses no place (owner, 2026-12-21).** TikTok's
graduate jobs state a limit of two and its experienced jobs state none, so ten applications to
experienced jobs leave both graduate places open. `withdrawn` is an undone application.

**The drain is that nothing is stored.** Every read counts again, so a held lead comes back by
itself when a kept one is skipped or closes, when an application is withdrawn, or when the window
passes (`UNSTATED_WINDOW_DAYS` where the text gives none, or the group's `period`). A cap's places
come back when an application is marked rejected or grows old. The owner who prefers a held lead
applies to it, and that application then uses the place.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Connection, Engine, select

from boardwatch.core.clock import to_naive_utc
from boardwatch.core.settings import Settings
from boardwatch.rank.application_limit import (
    EmployerGroups,
    GroupPlaces,
    load_employer_groups,
    read_application_limit,
)
from boardwatch.store.applications import APPLIED_STATUSES
from boardwatch.store.owner_holds import owner_holds
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.queries import current_posting_versions
from boardwatch.store.queue_state import manual_job_ids, reported_job_ids, skipped_job_ids
from boardwatch.store.tables import applications, companies, posting_versions, postings

if TYPE_CHECKING:  # its runtime import is function-local, to break the cycle with this module
    from boardwatch.store.delivery_queries import QueueRow


def _postings_under(
    conn: Connection, job_ids: Collection[int], employers: EmployerGroups, keys: Collection[str]
) -> dict[int, tuple[int, str]]:
    """posting id -> (job id, employer key), for each posting of `job_ids` under `keys`."""
    found: dict[int, tuple[int, str]] = {}
    for chunk in id_chunks(sorted(job_ids)):
        for row in conn.execute(
            select(postings.c.id, postings.c.job_id, companies.c.name)
            .join(companies, postings.c.company_id == companies.c.id)
            .where(postings.c.job_id.in_(chunk))
        ):
            group = employers.key(str(row.name))
            if group in keys:
                found[int(row.id)] = (int(row.job_id), group)
    return found


@dataclass(frozen=True)
class LimitStanding:
    #: Jobs held because their employer's limit is used up.
    reached: set[int] = field(default_factory=set)
    #: Jobs that hold a place.
    keeping: set[int] = field(default_factory=set)
    #: The places used, for each employer group with a lead under a limit or a cap.
    places: dict[str, GroupPlaces] = field(default_factory=dict)
    #: The lane and requisition copies among the leads; None when no lead is under a limit, because
    #: then nothing here asked.
    copies: set[int] | None = None


def limit_standing(
    conn: Connection, settings: Settings, rows: Sequence[QueueRow], *, now: datetime
) -> LimitStanding:
    """Which standing leads keep a place and which are held.

    `rows` must be EVERY delivered, unapplied lead. Which of them compete is decided here from the
    stored owner actions, never by the caller: a lead's copy or its rival can be under any company
    name, so a shorter list gives a different answer.
    """
    from boardwatch.delivery.api import best_first  # noqa: PLC0415 - import cycle
    from boardwatch.store.delivery_queries import (  # noqa: PLC0415 - import cycle
        lane_copy_posting_ids,
        lane_decision,
        requisition_copy_posting_ids,
    )

    employers = load_employer_groups(settings.config_dir)
    keys = {employers.key(row.company) for row in rows if row.under_a_limit}
    if not keys:
        return LimitStanding()
    places = _places_used(conn, employers, keys)
    withheld = (
        set(skipped_job_ids(conn)) | set(reported_job_ids(conn)) | set(owner_holds(conn))
        | set(manual_job_ids(conn))
    )
    lane_copy = lane_copy_posting_ids(conn)
    copies = lane_copy | requisition_copy_posting_ids(conn, standing=rows, lane_copy=lane_copy)
    competing = [
        row
        for row in rows
        if row.under_a_limit
        and row.job_id not in withheld
        and row.posting_id not in copies
        and lane_decision(row).lane == ""
    ]
    standing = LimitStanding(places=places, copies=copies)
    for row in best_first(conn, settings, competing):
        group = places[employers.key(row.company)]
        if group.full(row.application_limit, now):
            standing.reached.add(row.job_id)
        else:
            standing.keeping.add(row.job_id)
            group.take(row.application_limit)
    return standing


def _places_used(
    conn: Connection, employers: EmployerGroups, keys: Collection[str]
) -> dict[str, GroupPlaces]:
    """Each employer's places before the Apply list takes any: the applications sent."""
    submitted: dict[int, datetime | None] = {}
    rejected: set[int] = set()
    for row in conn.execute(
        select(applications.c.job_id, applications.c.submitted_at, applications.c.status)
        .where(applications.c.status.in_(APPLIED_STATUSES))
        .order_by(applications.c.attempt_no)
    ):
        job_id = int(row.job_id)
        submitted[job_id] = (
            None if row.submitted_at is None else to_naive_utc(row.submitted_at)
        )
        # The latest attempt speaks for the job, as for its date.
        (rejected.add if row.status == "rejected" else rejected.discard)(job_id)
    under = _postings_under(conn, submitted, employers, keys)
    stating = {
        under[posting_id][0]: under[posting_id][1]
        for posting_id, version in current_posting_versions(conn, list(under)).items()
        if read_application_limit(version.body_text) is not None
    }
    by_group: dict[str, list[datetime | None]] = defaultdict(list)
    for job_id, group in stating.items():
        by_group[group].append(submitted[job_id])
    still_open: dict[str, list[datetime | None]] = defaultdict(list)
    for job_id, group in dict(under.values()).items():
        if job_id not in rejected:
            still_open[group].append(submitted[job_id])
    return {
        key: GroupPlaces(
            applied=by_group[key],
            period=None if (rules := employers.rules.get(key)) is None else rules.period,
            cap=None if rules is None else rules.active,
            still_open=still_open[key],
        )
        for key in keys
    }


class SlateLimits:
    """The ranker's view of the same places, so a lead the queue would hold takes no slate slot.

    The standing leads are read once, when the first candidate under a limit or a cap asks: a
    shortlist where none is pays one body read per lead and nothing else.
    """

    def __init__(self, engine: Engine, settings: Settings, *, now: datetime) -> None:
        self._engine = engine
        self._settings = settings
        self._now = now
        self._standing: LimitStanding | None = None
        self._by_hand: set[int] = set()
        self._employers = load_employer_groups(settings.config_dir)
        #: Why `employer-groups.yaml` could not be used, or None.
        self.problem = self._employers.problem

    def admit(self, version_id: int | None, job_id: int | None, company: str) -> bool:
        """True, taking a place where a limit or a cap binds the job; False when one is used up.

        `version_id` is the version the ranker's own snapshot named. One body is read and dropped:
        holding many is what once pushed a run into swap.
        """
        with self._engine.connect() as conn:
            body = conn.execute(
                select(posting_versions.c.body_text).where(posting_versions.c.id == version_id)
            ).scalar_one_or_none()
            limit = None if body is None else read_application_limit(body)
            if limit is None and self._employers.cap_sentence(company) is None:
                return True
            if self._standing is None:
                self._standing = self._read(conn)
                self._by_hand = set(manual_job_ids(conn))
            # A reopened lead ranks again while it still stands in the queue. It has its place
            # already, or is on the by-hand list, which uses none.
            if job_id in self._standing.keeping or job_id in self._by_hand:
                return True
            group = self._employers.key(company)
            if group not in self._standing.places:
                self._standing.places.update(_places_used(conn, self._employers, {group}))
        places = self._standing.places[group]
        if places.full(limit, self._now):
            return False
        places.take(limit)
        return True

    def _read(self, conn: Connection) -> LimitStanding:
        from boardwatch.store.delivery_queries import (  # noqa: PLC0415 - import cycle
            delivered_unapplied,
        )

        rows = delivered_unapplied(conn, skipped=set())
        return limit_standing(conn, self._settings, rows, now=self._now)
