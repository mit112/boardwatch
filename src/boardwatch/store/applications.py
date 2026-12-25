"""Application / decision-state store (net-new spine; CLI workflow is P5).

applications is mutable state; every status change also appends an immutable
application_events row (from -> to). attempt_no supports reapplications per job.
Functions take the caller's open Connection.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any, Literal

from sqlalchemy import Connection, Row, func, insert, select, update

from boardwatch.core.clock import to_naive_utc, utcnow
from boardwatch.core.normalize import content_hash
from boardwatch.store.funnel_queries import job_id_for_posting
from boardwatch.store.queries import current_posting_versions
from boardwatch.store.tables import application_events, applications, postings

ApplicationStatus = Literal[
    "interested", "applied", "interviewing", "offer", "rejected", "withdrawn"
]

# Statuses that imply a submission actually happened. `interested` is excluded because it is
# `create_application`'s default and means only that a lead was tracked; `withdrawn` because it
# cannot distinguish withdrawing an application from withdrawing interest before applying.
#
# One catalog, two callers, and the reasons coincide rather than merely agreeing: the funnel
# counts these as conversions (`count_applied_for_postings`) and the ranker suppresses them
# (P6 item 5). Both ask the same question — did this job already receive an application? — so a
# status that should not count as a conversion is exactly one that should not suppress a lead.
# `withdrawn` falling outside the set is what makes `track status <id> withdrawn` the drain.
APPLIED_STATUSES = ("applied", "interviewing", "offer", "rejected")

# The event types that move an application's STATE. A `note` event records something the owner
# wrote down and changes nothing, so a reader asking "what put this application where it is"
# (`delivery_queries._mark_sources`) must skip it.
STATE_EVENTS = ("created", "status_change")
NOTE_EVENT = "note"

#: The keys of the `sent` object a move into `applied` records in its event's `detail_json`
#: (T385, D-734): what was sent and what boardwatch knew when it was. A CLOSED set, held by the
#: writer: `mark_job_applied` refuses any other shape, so a reader never meets a key it was not
#: built for and a missing key is never read as a null fact. `delivery.api.sent_snapshot` builds it.
SENT_KEYS = frozenset({
    # The delivered tailored artifact the PDF route would serve, and the bytes it pointed at.
    "artifact_id", "artifact_content_hash", "pdf_sha256", "pdf_uri", "pdf_missing_reason",
    # What rendered it, from that artifact's own `meta_json`; null on a row written before either.
    "persona", "bundle_identity",
    "posting_version_id",
    # Where the queue copy is filed once the mark is reconciled.
    "queue_folder",
    # What boardwatch showed for the lead at that moment (the detail pane's row), for T398.
    "score", "why", "lane", "coverage_fraction", "judge_verdict", "provider", "first_seen",
    "posted_at", "verdict",
})


class UnknownSentKeysError(ValueError):
    """A `sent` object whose keys are not exactly `SENT_KEYS`. Raised before anything is written."""


def append_application_event(
    conn: Connection,
    *,
    application_id: int,
    event_type: str,
    source: str,
    from_status: str | None = None,
    to_status: str | None = None,
    note: str | None = None,
    occurred_at: datetime | None = None,
    detail: dict[str, Any] | None = None,
) -> int:
    return int(
        conn.execute(
            insert(application_events).values(
                application_id=application_id, event_type=event_type, from_status=from_status,
                to_status=to_status, occurred_at=occurred_at or utcnow(), recorded_at=utcnow(),
                source=source, note=note, detail_json=detail,
            )
        ).inserted_primary_key[0]  # type: ignore[index]
    )


def create_application(
    conn: Connection,
    *,
    job_id: int,
    posting_version_id: int | None = None,
    status: ApplicationStatus = "interested",
    source: str = "user",
    occurred_at: datetime | None = None,
    detail: dict[str, Any] | None = None,
) -> int:
    """Create attempt N+1 for a job.

    `occurred_at` is when the application was *made*, defaulting to now. It moves
    `submitted_at` and the created event's `occurred_at`, and it deliberately does NOT move
    `created_at`/`updated_at`/`recorded_at`, which record when boardwatch learned of it. That
    split already exists in `application_events` (`occurred_at` vs `recorded_at`); this makes
    it reachable, so importing a history applied to in March does not stamp every row today.
    """
    now = utcnow()
    occurred = occurred_at or now
    next_attempt = int(
        conn.execute(
            select(func.coalesce(func.max(applications.c.attempt_no), 0) + 1).where(
                applications.c.job_id == job_id
            )
        ).scalar_one()
    )
    app_id = int(
        conn.execute(
            insert(applications).values(
                job_id=job_id, posting_version_id=posting_version_id, attempt_no=next_attempt,
                status=status, created_at=now, updated_at=now,
                submitted_at=occurred if status == "applied" else None,
            )
        ).inserted_primary_key[0]  # type: ignore[index]
    )
    append_application_event(
        conn, application_id=app_id, event_type="created", to_status=status,
        source=source, occurred_at=occurred, detail=detail,
    )
    return app_id


def get_application(conn: Connection, application_id: int) -> Row[Any] | None:
    return conn.execute(
        select(applications).where(applications.c.id == application_id)
    ).one_or_none()


def get_applications(conn: Connection, job_id: int) -> list[Row[Any]]:
    return list(
        conn.execute(
            select(applications)
            .where(applications.c.job_id == job_id)
            .order_by(applications.c.attempt_no)
        ).all()
    )


def applied_job_ids(conn: Connection) -> dict[int, str]:
    """Jobs that already carry a submitted application, mapped to the status that says so.

    The whole table, unfiltered by job: `applications` has 0 rows on every store measured so
    far and cannot plausibly outgrow the shortlist it is joined against, so paying for an `IN`
    list here would buy nothing and would reintroduce the 32,766-parameter cap that
    `load_dispositions` documents.

    Keyed on `job_id`, the canonical anchor, so an application survives its posting being
    revised, closed, or regrouped onto another job. The status is returned rather than a bare
    set because the `--include-applied` drain shows it: "already applied" and "already
    rejected" are different things to be told about a lead you are looking at again.

    When a job has several attempts, the winner is the last **submitted** one by `attempt_no` —
    the filter runs before the ordering. So `track add --new-attempt` does NOT supersede an
    earlier submission: it writes a fresh row at `create_application`'s default `interested`,
    which is outside the catalog, so an attempt 1 of `rejected` keeps governing and the job
    stays suppressed as "already applied (rejected)".

    That is the intended direction — the question this answers is "did this job already receive
    an application?", and one that was rejected still did — but it means the drain for a
    deliberate re-application is `top --include-applied`, or withdrawing the OLD attempt, not
    starting a new one. Recorded because the natural reading of `--new-attempt` is the opposite.
    """
    rows = conn.execute(
        select(applications.c.job_id, applications.c.status)
        .where(applications.c.status.in_(APPLIED_STATUSES))
        .order_by(applications.c.job_id, applications.c.attempt_no)
    ).all()
    return {int(row.job_id): str(row.status) for row in rows}


def applied_dates(conn: Connection) -> dict[int, datetime]:
    """job_id -> when the owner last applied to it, naive UTC, for `applied_job_ids`' jobs. An
    import can carry no `submitted_at`; the day it was recorded stands in for it."""
    at = func.max(func.coalesce(applications.c.submitted_at, applications.c.created_at))
    return {
        int(row.job_id): row.at
        for row in conn.execute(
            select(applications.c.job_id, at.label("at"))
            .where(applications.c.status.in_(APPLIED_STATUSES))
            .group_by(applications.c.job_id)
        )
    }


@dataclass(frozen=True)
class AppliedTwin:
    """A posting on ANOTHER job, already applied to, whose current body is byte-identical."""

    posting_id: int
    #: The twin's own job, so a reader can tell it apart from the lead's other applications (T401).
    job_id: int
    title: str
    locations: tuple[str, ...]
    #: The latest submitted attempt's `submitted_at`, naive UTC. `None` where an application was
    #: recorded straight into a later status and never carried one (an import).
    applied_at: datetime | None


def applied_identical_jds(conn: Connection) -> dict[int, list[AppliedTwin]]:
    """Every posting mapped to the postings it annotates with: same `company_id`, same current
    `content_hash`, a DIFFERENT job, and that job carrying an application in `APPLIED_STATUSES`.

    Display evidence only (T125). Nothing reads this to suppress, merge or re-rank: a new-ID
    repost with an unchanged body can be a new opening, so the owner is told, not overruled.

    ONE statement with no id list, driven from the applied side — the join starts at the few
    applied jobs and reaches leads through `ix_postings_content_hash` — so the caller filters to
    the rows it serves and the parameter cap `param_chunks` documents never applies. The
    applied-job subquery is `applied_job_ids`' own filter; `max(submitted_at)` is its date.

    Each list is ordered most recent application first, then by posting id, so "the first entry"
    is stable across renders.

    The empty body is excluded (F9): two empty bodies at one company are not the same JD, and 770
    live postings carry that hash. Derived from `content_hash("")`, as `EMPTY_BODY_HASH` is in
    `delivery_queries` — which imports this module, so it is derived here rather than imported.
    """
    applied = (
        select(
            applications.c.job_id,
            func.max(applications.c.submitted_at).label("applied_at"),
        )
        .where(applications.c.status.in_(APPLIED_STATUSES))
        .group_by(applications.c.job_id)
        .subquery("applied")
    )
    twin = postings.alias("twin")
    lead = postings.alias("lead")
    rows = conn.execute(
        select(
            lead.c.id.label("lead_id"),
            twin.c.id,
            twin.c.job_id,
            twin.c.title,
            twin.c.locations_json,
            applied.c.applied_at,
        )
        .select_from(
            applied.join(twin, twin.c.job_id == applied.c.job_id).join(
                lead,
                (lead.c.company_id == twin.c.company_id)
                & (lead.c.content_hash == twin.c.content_hash)
                & (lead.c.job_id != twin.c.job_id),
            )
        )
        .where(twin.c.content_hash != content_hash(""))
        .order_by(lead.c.id, applied.c.applied_at.desc().nulls_last(), twin.c.id)
    ).all()
    twins: dict[int, list[AppliedTwin]] = {}
    for row in rows:
        twins.setdefault(int(row.lead_id), []).append(
            AppliedTwin(
                posting_id=int(row.id),
                job_id=int(row.job_id),
                title=str(row.title),
                locations=tuple(row.locations_json or ()),
                applied_at=row.applied_at,
            )
        )
    return twins


#: The interview stages a move into `interviewing` may name (T397, after JobOps' stages). Closed:
#: a stage outside it is refused, never stored. The status stays `interviewing` whatever the stage.
INTERVIEW_STAGES = ("recruiter_screen", "assessment", "technical", "onsite", "final")


class StatusChangeError(ValueError):
    """A status change's date or stage the ledger cannot hold (T397)."""


def status_change_fields(
    *,
    to_status: str,
    day: str | None,
    stage: str | None,
    not_before: datetime | None,
    now: datetime | None = None,
) -> tuple[datetime | None, dict[str, Any] | None]:
    """`occurred_at` and `detail` for a status change the person dates `day` (an ISO date, read
    in this machine's local time zone) and, for a move into `interviewing`, gives a `stage`.

    `not_before` is `latest_event_at`: the newest status change, else the submission. The ledger
    is read in `occurred_at` order, so a change may not be dated before what it follows (an
    answer before its application, a re-apply before the withdrawal it undoes).

    No day is now, as before (None, so the writer stamps it). Today is now too. An earlier day is
    that day's local noon, moved up to `not_before` when both fall on one day. A day after today,
    a day before `not_before`'s, a stage outside `INTERVIEW_STAGES`, and a stage on any other
    move are refused with `StatusChangeError`. A response logged a week late then reads as on
    time.
    """
    detail: dict[str, Any] | None = None
    if stage is not None:
        if stage not in INTERVIEW_STAGES:
            raise StatusChangeError(f"stage must be one of: {', '.join(INTERVIEW_STAGES)}")
        if to_status != "interviewing":
            raise StatusChangeError("a stage goes only with a move to interviewing")
        detail = {"stage": stage}
    if day is None:
        return None, detail
    try:
        on = date.fromisoformat(day)
    except ValueError as exc:
        raise StatusChangeError(f"{day!r} is not a date (YYYY-MM-DD)") from exc
    current = now or utcnow()
    today = current.replace(tzinfo=UTC).astimezone().date()
    if on > today:
        raise StatusChangeError(f"{on} is in the future")
    if not_before is not None:
        floor_on = not_before.replace(tzinfo=UTC).astimezone().date()
        if on < floor_on:
            raise StatusChangeError(
                f"{on} is before this application's last recorded change ({floor_on})"
            )
    if on == today:
        return current, detail
    noon = datetime(on.year, on.month, on.day, 12).astimezone().astimezone(UTC)
    moment = noon.replace(tzinfo=None)
    return (moment if not_before is None else max(moment, not_before)), detail


def latest_event_at(conn: Connection, application_id: int) -> datetime | None:
    """The floor for dating the next status change: the newest `status_change`, else the
    submission. A `created` event is bookkeeping (`track add` records a lead you may have
    applied to days earlier), so it bounds nothing.

    An UNDATED import has no floor (group D follow-up 14): its `submitted_at` is the moment it
    was imported, not when it was sent, so an answer that came months before the import must
    still be recordable. It is recognised as `reports.outcomes.load_records` recognises it: an
    `import` creation stamped at the row's own `created_at`."""
    # In Python, not `MAX()`: stored timestamps mix naive-UTC and offset-carrying text, and SQL
    # would compare the text (`withdrawal_queries` says the same of `occurred_at`).
    changes = [
        to_naive_utc(at)
        for at in conn.execute(
            select(application_events.c.occurred_at).where(
                application_events.c.application_id == application_id,
                application_events.c.event_type == "status_change",
            )
        ).scalars()
        if at is not None
    ]
    if changes:
        return max(changes)
    # Local: `lead_aging_queries` imports this module, so a module-level import would be a cycle.
    from boardwatch.store.lead_aging_queries import IMPORT_SOURCE  # noqa: PLC0415

    row = conn.execute(
        select(applications.c.submitted_at, applications.c.created_at).where(
            applications.c.id == application_id
        )
    ).one_or_none()
    if row is None or row.submitted_at is None:
        return None
    created = conn.execute(
        select(application_events.c.occurred_at).where(
            application_events.c.application_id == application_id,
            application_events.c.event_type == "created",
            application_events.c.source == IMPORT_SOURCE,
        )
    ).scalar_one_or_none()
    if created is not None and to_naive_utc(created) == to_naive_utc(row.created_at):
        return None
    return to_naive_utc(row.submitted_at)


def _entry_correction_submitted_at(
    conn: Connection,
    application_id: int,
    *,
    to_status: ApplicationStatus,
    from_status: str,
    revert: bool,
    occurred_at: datetime,
) -> datetime | None:
    """The date to stamp when this move corrects the entry answer, else None.

    The condition is `reports.outcomes.cycle`'s own (reused, not reinterpreted): feeding the
    ledger plus the pending move through `cycle` and finding its entry rewritten as `applied`
    at the entry event's date. A note between the entry and its correction does not block it
    (`cycle` skips notes), and a revert correcting the entry counts the same way.

    An UNDATED import — its own creation event `source = 'import'` stamped at the
    application's `created_at` — falls through to the caller, which stamps the correction
    date as today does: the entry event carries only the import time, not when anything was
    sent, so stamping it would keep a date the report itself treats as unknown.
    """
    # Local: `reports.outcomes` imports `APPLIED_STATUSES` from this module, so a module-level
    # import would be a cycle (the same reason `latest_event_at` imports `lead_aging_queries`
    # locally).
    from boardwatch.reports.outcomes import (  # noqa: PLC0415
        Event as OutcomeEvent,
    )
    from boardwatch.reports.outcomes import cycle  # noqa: PLC0415
    from boardwatch.store.lead_aging_queries import IMPORT_SOURCE  # noqa: PLC0415

    rows = list(
        conn.execute(
            select(
                application_events.c.event_type,
                application_events.c.from_status,
                application_events.c.to_status,
                application_events.c.occurred_at,
                application_events.c.recorded_at,
                application_events.c.source,
                application_events.c.detail_json,
            )
            .where(application_events.c.application_id == application_id)
            .order_by(application_events.c.id)
        ).all()
    )
    if not rows:
        return None
    # The pending move, as `set_application_status` will write it.
    pending = OutcomeEvent(
        to_status, to_naive_utc(occurred_at), to_naive_utc(occurred_at),
        event_type="status_change", from_status=from_status, revert=revert,
    )
    events = tuple(
        OutcomeEvent(
            r.to_status,
            to_naive_utc(r.occurred_at),
            to_naive_utc(r.recorded_at),
            event_type=str(r.event_type),
            from_status=r.from_status,
            source=r.source,
            revert=isinstance(r.detail_json, dict) and r.detail_json.get("revert") is True,
        )
        for r in rows
    ) + (pending,)
    # Before the move, the cycle's entry (the latest cycle's first kept event). An entry
    # correction is exactly `cycle` rewriting THAT entry, so compare the two cycles' heads:
    # the pending move rewrites the entry iff the head after is the entry with `to_status`
    # `applied` and `from_status` cleared, everything else (dates, source, kind) unchanged —
    # which also rules out the pending move merely heading a fresh cycle, or deleting a
    # mid-cycle answer (there the head after is the entry itself, unchanged).
    before_cycle = cycle(events[:-1])
    if not before_cycle:
        return None
    entry = before_cycle[0]
    after_cycle = cycle(events)
    if not after_cycle:
        return None
    corrected = after_cycle[0]
    if corrected == entry or corrected != replace(entry, to_status="applied",
                                                  from_status=None):
        return None
    # An undated import entry: fall through (see docstring).
    if entry.event_type == "created" and entry.source == IMPORT_SOURCE:
        created_at = conn.execute(
            select(applications.c.created_at).where(applications.c.id == application_id)
        ).scalar_one()
        if entry.occurred_at == to_naive_utc(created_at):
            return None
    return corrected.occurred_at


def set_application_status(
    conn: Connection,
    *,
    application_id: int,
    to_status: ApplicationStatus,
    source: str,
    note: str | None = None,
    occurred_at: datetime | None = None,
    detail: dict[str, Any] | None = None,
    revert: bool = False,
) -> None:
    """Move one application to `to_status`, appending its `status_change` event.

    `revert` marks the move as an UNDO of the change before it (group D follow-up 12): the event
    carries `{"revert": true}`, and a move back into applied keeps the `submitted_at` the
    application already had, since undoing a withdrawal is not a new submission. The report
    reads a revert as cancelling the event it undoes (`reports.outcomes.cycle`)."""
    current = conn.execute(
        select(applications.c.status, applications.c.submitted_at).where(
            applications.c.id == application_id
        )
    ).one()
    occurred = occurred_at or utcnow()
    submitted_at = current.submitted_at
    # Local, as in `_entry_correction_submitted_at`: `reports.outcomes` imports this module.
    from boardwatch.reports.outcomes import RESPONSE_STATUSES  # noqa: PLC0415

    entry_correction_at = (
        _entry_correction_submitted_at(
            conn, application_id, to_status=to_status, from_status=current.status,
            revert=revert, occurred_at=occurred,
        )
        # Only a move out of an answer can correct an entry answer; every other move into applied
        # (the common case) skips the ledger read.
        if to_status == "applied" and current.status in RESPONSE_STATUSES
        else None
    )
    # Stamped on a move into applied from outside the applied set: the first submission, or a
    # new one after an undo (`withdrawn`), whose date the earlier mark's would misstate (T335).
    # An entry correction (entered as an answer, then corrected to applied) keeps the entry date
    # instead: `reports.outcomes.cycle` rewrites such an entry as applied at its own date, so the
    # store stamps that date too.
    if entry_correction_at is not None:
        submitted_at = entry_correction_at
    elif to_status == "applied" and (
        submitted_at is None or (current.status not in APPLIED_STATUSES and not revert)
    ):
        submitted_at = occurred
    if revert:
        detail = {**(detail or {}), "revert": True}
    conn.execute(
        update(applications)
        .where(applications.c.id == application_id)
        .values(status=to_status, updated_at=utcnow(), submitted_at=submitted_at)
    )
    append_application_event(
        conn, application_id=application_id, event_type="status_change",
        from_status=current.status, to_status=to_status, source=source, note=note,
        occurred_at=occurred, detail=detail,
    )


def add_application_note(
    conn: Connection, *, application_id: int, note: str, source: str
) -> int:
    """Append a free-text note to an application's ledger without touching its status.

    Its own event type rather than a `status_change` from a status to itself: the ledger is read
    as a list of transitions, and a self-transition would claim a move that never happened.
    """
    return append_application_event(
        conn, application_id=application_id, event_type=NOTE_EVENT, source=source, note=note
    )


def get_application_events(conn: Connection, application_id: int) -> list[Row[Any]]:
    return list(
        conn.execute(
            select(application_events)
            .where(application_events.c.application_id == application_id)
            .order_by(application_events.c.id)
        ).all()
    )


def latest_sent(events: list[Row[Any]]) -> dict[str, Any] | None:
    """The `sent` object of the newest event that carries one (T386), or None.

    The newest, because a mark after an undo is a new submission that records the bytes sent that
    time (D-734). None is absent (an import, a mark before T385, a failed snapshot), never "nothing
    was sent".
    """
    for event in reversed(events):
        sent = (event.detail_json or {}).get("sent")
        if isinstance(sent, dict):
            return sent
    return None


def latest_sent_by_application(conn: Connection) -> dict[int, dict[str, Any]]:
    """`latest_sent` for every application at once, keyed by application id: one statement for
    the applied page rather than one ledger read per row."""
    rows = conn.execute(
        select(application_events.c.application_id, application_events.c.detail_json)
        .where(func.json_extract(application_events.c.detail_json, "$.sent").is_not(None))
        .order_by(application_events.c.id)
    ).all()
    latest: dict[int, dict[str, Any]] = {}
    for row in rows:
        sent = (row.detail_json or {}).get("sent")
        if isinstance(sent, dict):
            latest[int(row.application_id)] = sent
    return latest


def check_sent(sent: dict[str, Any] | None) -> None:
    """Refuse a `sent` object whose keys are not exactly `SENT_KEYS`. Called before any write."""
    if sent is not None and set(sent) != SENT_KEYS:
        raise UnknownSentKeysError(
            f"sent keys differ from SENT_KEYS: extra {sorted(set(sent) - SENT_KEYS)}, "
            f"missing {sorted(SENT_KEYS - set(sent))}"
        )


def sent_detail(
    sent: dict[str, Any] | None, *, posting_version_id: int | None
) -> dict[str, Any] | None:
    """The `detail_json` for an event that records a move into applied, or None without `sent`.

    `mark_job_applied` and `track add --status applied` both write through here, and both have
    called `check_sent` before writing anything. `posting_version_id` is the version current
    INSIDE the write transaction, and it replaces the snapshot's, which was read before it. On a
    CREATED mark that is the version A4 pins, so a JD revision committed in between cannot split
    the event from the application. On a TRANSITIONED mark it is the JD the person applied
    against, which can be newer than the version the attempt was first tracked at.
    """
    check_sent(sent)
    if sent is None:
        return None
    return {"sent": {**sent, "posting_version_id": posting_version_id}}


class MarkOutcome(StrEnum):
    """What `mark_job_applied` did, typed so no caller classifies it by string-matching prose.

    `NO_POSTING` and `NO_JOB` are separate members because `track add` collapses them into one
    message ("no posting <id>") while they are different faults: an id the user mistyped versus a
    posting the grouper never anchored. `postings.job_id` is nullable in the table and held NOT
    NULL by a trigger, so `NO_JOB` is the defensive branch for a store written before that trigger
    existed, not a state this codebase can produce.
    """

    CREATED = "created"
    TRANSITIONED = "transitioned"
    UNCHANGED = "unchanged"
    NO_POSTING = "no_posting"
    NO_JOB = "no_job"


@dataclass(frozen=True)
class MarkResult:
    """The outcome plus the ids it applies to. Both ids are None on a lookup failure."""

    outcome: MarkOutcome
    job_id: int | None = None
    application_id: int | None = None


def mark_job_applied(
    conn: Connection,
    *,
    posting_id: int,
    source: str,
    sent: dict[str, Any] | None = None,
    revert: bool = False,
) -> MarkResult:
    """Record "I applied to this" for the job behind `posting_id`, idempotently.

    The single writer for that intent: `track add` returns early when the job carries ANY
    application (including the `interested` one it just made), `track status` needs an
    application id rather than a posting id, and `set_application_status` appends an event
    unconditionally. None of the three is safe for an endpoint a browser can re-POST.

    So the applied-already case returns `UNCHANGED` and appends **no** `application_events`
    row and touches no column — not even `updated_at`. An immutable event log is only readable
    if every row in it records something that happened, and a refresh is not an event.

    The unit is the canonical `job_id`, never the posting (`applications` keys on it), so
    marking one posting applied makes every sibling posting on the same job read as applied.
    `submitted_at` is set by `set_application_status` on a transition into applied from outside
    `APPLIED_STATUSES`, and a repeat mark never re-stamps it, because the `UNCHANGED` path never
    writes. Re-marking an attempt that was undone does re-stamp it: that is a new submission.

    `sent` (T385) is what was sent, built by the caller BEFORE its write transaction
    (`delivery.api.sent_snapshot`: a detail read and a PDF hash are too slow to hold the write
    lock for). It goes into the `detail_json` of the event that records the move into applied,
    on both the CREATED and the TRANSITIONED path, and nowhere on `UNCHANGED`: the snapshot of a
    re-POST would name whatever the PDF path holds NOW, which after a re-tailor is a résumé that
    was never sent. Its keys must be exactly `SENT_KEYS`, checked before any write.

    `revert` is the Undo of `mark_job_unapplied` (group D follow-up 12): the attempt goes back
    to the status its withdrawal left (`applied`, or the answer it had), with its `submitted_at`
    kept and no new `sent`, because it is the same submission.
    It acts only on an attempt that is `withdrawn` now; anything else is `UNCHANGED`.

    Runs entirely in the caller's transaction; it never begins or commits.
    """
    check_sent(sent)
    job_id = job_id_for_posting(conn, posting_id)
    if job_id is None:
        # job_id_for_posting returns None for both "no such posting" and "posting has no job",
        # so the posting's existence is what separates them.
        found = conn.execute(
            select(postings.c.id).where(postings.c.id == posting_id)
        ).scalar_one_or_none()
        return MarkResult(MarkOutcome.NO_POSTING if found is None else MarkOutcome.NO_JOB)
    attempts = get_applications(conn, job_id)
    if attempts:
        # Ordered by attempt_no, so the last row is the live attempt. A `--new-attempt` row
        # sitting at `interested` above a submitted one is what the user is now marking.
        latest = attempts[-1]
        application_id = int(latest.id)
        if latest.status in APPLIED_STATUSES or (revert and latest.status != "withdrawn"):
            return MarkResult(MarkOutcome.UNCHANGED, job_id=job_id, application_id=application_id)
        if revert:
            # Back to the status the withdrawal took it from (an answered attempt stays
            # answered), `applied` when the ledger does not say.
            came_from = conn.execute(
                select(application_events.c.from_status)
                .where(
                    application_events.c.application_id == application_id,
                    application_events.c.event_type == "status_change",
                    application_events.c.to_status == "withdrawn",
                )
                .order_by(application_events.c.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            set_application_status(
                conn, application_id=application_id,
                to_status=came_from if came_from in APPLIED_STATUSES else "applied",
                source=source, revert=True,
            )
            return MarkResult(
                MarkOutcome.TRANSITIONED, job_id=job_id, application_id=application_id
            )
        now_version = current_posting_versions(conn, [posting_id]).get(posting_id)
        set_application_status(
            conn, application_id=application_id, to_status="applied", source=source,
            detail=sent_detail(
                sent,
                posting_version_id=(
                    now_version.posting_version_id if now_version is not None else None
                ),
            ),
        )
        return MarkResult(MarkOutcome.TRANSITIONED, job_id=job_id, application_id=application_id)
    if revert:  # nothing was ever recorded, so there is nothing to undo
        return MarkResult(MarkOutcome.UNCHANGED, job_id=job_id)
    # A4: link the version the application was made against. A posting with no version row
    # links nothing rather than failing.
    current = current_posting_versions(conn, [posting_id]).get(posting_id)
    pinned = current.posting_version_id if current is not None else None
    return MarkResult(
        MarkOutcome.CREATED,
        job_id=job_id,
        application_id=create_application(
            conn,
            job_id=job_id,
            posting_version_id=pinned,
            status="applied",
            source=source,
            detail=sent_detail(sent, posting_version_id=pinned),
        ),
    )


def mark_job_unapplied(conn: Connection, *, posting_id: int, source: str) -> MarkResult:
    """Undo "I applied to this" for the job behind `posting_id`, idempotently.

    The exact inverse of `mark_job_applied`, and it exists because the review page's undo
    otherwise only restores a row on screen: the `applications` row it just wrote stays
    `applied` forever, `applied_job_ids` keeps reporting the job as a conversion, and
    `delivered_unapplied` never offers the lead again. An undo that leaves the store asserting
    the opposite of what the owner now says is worse than no undo at all.

    The transition is to **`withdrawn`**, which is deliberately outside `APPLIED_STATUSES` — so
    the lead returns to the queue by itself, through the same read that removed it, with no
    second mechanism to keep in step. `track status <id> withdrawn` is already documented as
    that drain; this is the same drain reached from a posting id.

    **The applied event is never deleted or rewritten.** `set_application_status` appends a
    second `status_change` row, so the log reads "applied, then withdrawn" — which is what
    happened. `submitted_at` is left standing for the same reason: erasing it would make an
    application that really was submitted read as one that never was. A later re-mark moves the
    attempt back into applied from outside the set, and `set_application_status` re-stamps it then.

    Idempotency mirrors `mark_job_applied` and is the exact complement of it. That function
    returns `UNCHANGED` precisely when the latest attempt is in `APPLIED_STATUSES`; this one
    acts precisely then, and returns `UNCHANGED` with **no** event for every other state — a
    job with no attempts at all, an attempt still at `interested`, and an attempt already
    `withdrawn`. All three already read as not-applied, so there is nothing to undo, and a
    re-POST from a browser must not append an event that records nothing.

    Runs entirely in the caller's transaction; it never begins or commits.
    """
    job_id = job_id_for_posting(conn, posting_id)
    if job_id is None:
        found = conn.execute(
            select(postings.c.id).where(postings.c.id == posting_id)
        ).scalar_one_or_none()
        return MarkResult(MarkOutcome.NO_POSTING if found is None else MarkOutcome.NO_JOB)
    attempts = get_applications(conn, job_id)
    if not attempts:
        return MarkResult(MarkOutcome.UNCHANGED, job_id=job_id)
    latest = attempts[-1]
    application_id = int(latest.id)
    if latest.status not in APPLIED_STATUSES:
        return MarkResult(MarkOutcome.UNCHANGED, job_id=job_id, application_id=application_id)
    set_application_status(
        conn, application_id=application_id, to_status="withdrawn", source=source
    )
    return MarkResult(MarkOutcome.TRANSITIONED, job_id=job_id, application_id=application_id)
