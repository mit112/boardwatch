"""Review-queue skip, report and follow-up state, stored on the generic `app_state` KV table.

Two independent queue-exclusion dimensions share this file because they share one mechanism:
a **skip** is "not interested", a **report** is "this looks wrongly-eligible, hold it for
investigation". Both take a lead out of the review queue, both key on the canonical `job_id`,
and both are recoverable (`unmark_*`). Neither is an application. See the report functions
below the skip ones.

A **follow-up** is the third key here and the one that excludes NOTHING: it is a date pinned to a
lead, so it changes no lane and no state. It shares this file only because it shares the
mechanism. See the follow-up functions at the bottom. A **dispute** is the fourth, and excludes
nothing either: the owner's disagreement with an `ineligible` verdict, kept for the audit. A
**manual** lead is the fifth, and an exclusion like skip and report: "I will apply to this by hand".
A **not-senior** mark is the sixth, and excludes nothing: the owner read a lead held as above their
level and says it is not.

Skip deliberately does NOT live in `applications`. Two independent reasons, and either one
alone would be enough:

* `ApplicationStatus` is a closed catalog and `applications` carries a matching CHECK
  constraint, so adding a `skipped` member means a full SQLite table rebuild — for state that
  is neither a decision about an employer nor part of the immutable event log.
* An `applications` row asserts "I engaged with this employer", which is the opposite of what
  skipping a lead says. `applied_job_ids` and the funnel both read that table as conversions;
  a skip landing in it would inflate every one of those counts.

So a skip is one row: `queue.skipped.<job_id>` -> the ISO-8601 instant it was skipped. Keyed
on the canonical `job_id`, matching `applications`, so a skip survives its posting being revised
or closed. Skip and applied are independent dimensions and a job may be both; nothing here reads
`applications`.

**Regrouping does not carry these keys — it refuses instead.** Every reader resolves a job action
through the posting's CURRENT job id, so a merge would strand the key on a job nothing anchors,
and nothing else records the owner's intent to recover it from. `store/regroup.py`'s
`queue_action_job_ids` therefore adds any job carrying one of these keys to the set a
regrouping may not move a posting off, exactly as a job carrying an application already is.
Combining two members' exclusions, or resolving two follow-up dates, is a merge policy nobody has
specified; a refused group keeps a statement that is unambiguously the owner's.

Functions take the caller's open Connection and never begin or commit.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Connection, delete, select

from boardwatch.store.app_state import set_state
from boardwatch.store.tables import app_state

SKIP_KEY_PREFIX = "queue.skipped."


def _skip_key(job_id: int) -> str:
    return f"{SKIP_KEY_PREFIX}{job_id}"


def mark_job_skipped(conn: Connection, *, job_id: int, at: datetime) -> None:
    """Skip a job. Idempotent: a repeat re-stamps `at` rather than failing on the text PK."""
    set_state(conn, _skip_key(job_id), at.isoformat())


def unmark_job_skipped(conn: Connection, *, job_id: int) -> None:
    """Un-skip a job. A job that was never skipped is a no-op, not an error."""
    conn.execute(delete(app_state).where(app_state.c.key == _skip_key(job_id)))


def skipped_job_ids(conn: Connection) -> dict[int, str]:
    """job_id -> the ISO-8601 instant it was skipped, for every skipped job.

    ONE statement for the whole set: the queue holds hundreds of leads and asks this question
    once per render, so a key lookup per job would be hundreds of round trips. The prefix
    contains no LIKE metacharacter (`%` or `_`), so it needs no ESCAPE clause.

    `app_state` is shared with the digest and notify cursors, so the prefix match is a filter
    over a mixed namespace and anything that is not a skip key is ignored. A key whose suffix
    is not a decimal integer is ignored too: `isdecimal` rather than `isdigit` because
    `"²".isdigit()` is True while `int("²")` raises, which would turn one hand-edited row into
    a crashed queue.
    """
    rows = conn.execute(
        select(app_state.c.key, app_state.c.value).where(
            app_state.c.key.like(f"{SKIP_KEY_PREFIX}%")
        )
    ).all()
    skipped: dict[int, str] = {}
    for row in rows:
        suffix = str(row.key)[len(SKIP_KEY_PREFIX) :]
        if not suffix.isdecimal():
            continue
        # The key's presence is the skip; `value` is nullable, so a NULL reads as no timestamp
        # rather than un-skipping the job.
        skipped[int(suffix)] = "" if row.value is None else str(row.value)
    return skipped


# ---------------------------------------------------------------------------------------- report
#
# A report is the same mechanism as a skip on a DIFFERENT key, and deliberately so: the two are
# independent dimensions (a lead can be neither, either, or both), so they must not share a row.
# `queue.reported.<job_id>` -> the ISO-8601 instant it was reported. The read logic mirrors
# `skipped_job_ids` rather than sharing a helper so that the skip reader — pinned by several tests
# on its exact single-statement SQL — is left byte-for-byte unchanged.

REPORT_KEY_PREFIX = "queue.reported."


def _report_key(job_id: int) -> str:
    return f"{REPORT_KEY_PREFIX}{job_id}"


def mark_job_reported(conn: Connection, *, job_id: int, at: datetime) -> None:
    """Flag a job as wrongly-eligible, for investigation. Idempotent: a repeat re-stamps `at`."""
    set_state(conn, _report_key(job_id), at.isoformat())


def unmark_job_reported(conn: Connection, *, job_id: int) -> None:
    """Un-report a job. A job that was never reported is a no-op, not an error."""
    conn.execute(delete(app_state).where(app_state.c.key == _report_key(job_id)))


def reported_job_ids(conn: Connection) -> dict[int, str]:
    """job_id -> the ISO-8601 instant it was reported, for every reported job.

    ONE statement for the whole set, and the same prefix-scoping and `isdecimal` guard the skip
    reader uses — see `skipped_job_ids` for why each of those matters.
    """
    rows = conn.execute(
        select(app_state.c.key, app_state.c.value).where(
            app_state.c.key.like(f"{REPORT_KEY_PREFIX}%")
        )
    ).all()
    reported: dict[int, str] = {}
    for row in rows:
        suffix = str(row.key)[len(REPORT_KEY_PREFIX) :]
        if not suffix.isdecimal():
            continue
        reported[int(suffix)] = "" if row.value is None else str(row.value)
    return reported


# --------------------------------------------------------------------------------------- dispute
#
# The mirror image of a report: a report says "this was called eligible and looks wrong", a dispute
# says "this was called INELIGIBLE and looks wrong". Like a follow-up it excludes nothing — the
# rules' verdict stands and the lead stays drained to `_ineligible` — so it is a record of the
# owner's disagreement for whoever audits precision next, not a queue action.
# `queue.disputed.<job_id>` -> the ISO-8601 instant it was disputed. The reader mirrors
# `reported_job_ids` for the reason that one gives.

DISPUTE_KEY_PREFIX = "queue.disputed."


def _dispute_key(job_id: int) -> str:
    return f"{DISPUTE_KEY_PREFIX}{job_id}"


def mark_job_disputed(conn: Connection, *, job_id: int, at: datetime) -> None:
    """Record that the owner disputes a job's rejection. Idempotent: a repeat re-stamps `at`."""
    set_state(conn, _dispute_key(job_id), at.isoformat())


def unmark_job_disputed(conn: Connection, *, job_id: int) -> None:
    """Withdraw a dispute. A job that was never disputed is a no-op, not an error."""
    conn.execute(delete(app_state).where(app_state.c.key == _dispute_key(job_id)))


def disputed_job_ids(conn: Connection) -> dict[int, str]:
    """job_id -> the ISO-8601 instant it was disputed, for every disputed job. ONE statement."""
    rows = conn.execute(
        select(app_state.c.key, app_state.c.value).where(
            app_state.c.key.like(f"{DISPUTE_KEY_PREFIX}%")
        )
    ).all()
    disputed: dict[int, str] = {}
    for row in rows:
        suffix = str(row.key)[len(DISPUTE_KEY_PREFIX) :]
        if not suffix.isdecimal():
            continue
        disputed[int(suffix)] = "" if row.value is None else str(row.value)
    return disputed


# ---------------------------------------------------------------------------------------- manual
#
# The fifth key, and the third queue EXCLUSION: "I will apply to this one by hand". A lead behind an
# account wall (Workday, SuccessFactors, an employer's own candidate portal) or one the owner simply
# chose to apply to themselves has nowhere else to go — a skip says "not interested" and drains to
# `_skipped` for good, a report disputes the verdict. A manual lead is live work the owner WANTS,
# so it leaves Jobs to explore for its own list and its own `_manual` drain, and stays recoverable.
# `queue.manual.<job_id>` -> the ISO-8601 instant it was moved. The reader mirrors
# `reported_job_ids` for the reason that one gives.

MANUAL_KEY_PREFIX = "queue.manual."


def _manual_key(job_id: int) -> str:
    return f"{MANUAL_KEY_PREFIX}{job_id}"


def mark_job_manual(conn: Connection, *, job_id: int, at: datetime) -> None:
    """Move a job to the apply-by-hand list. Idempotent: a repeat re-stamps `at`."""
    set_state(conn, _manual_key(job_id), at.isoformat())


def unmark_job_manual(conn: Connection, *, job_id: int) -> None:
    """Move a job back out of the apply-by-hand list. A job never moved is a no-op, not an error."""
    conn.execute(delete(app_state).where(app_state.c.key == _manual_key(job_id)))


def manual_job_ids(conn: Connection) -> dict[int, str]:
    """job_id -> the ISO-8601 instant it was moved to the apply-by-hand list. ONE statement."""
    rows = conn.execute(
        select(app_state.c.key, app_state.c.value).where(
            app_state.c.key.like(f"{MANUAL_KEY_PREFIX}%")
        )
    ).all()
    manual: dict[int, str] = {}
    for row in rows:
        suffix = str(row.key)[len(MANUAL_KEY_PREFIX) :]
        if not suffix.isdecimal():
            continue
        manual[int(suffix)] = "" if row.value is None else str(row.value)
    return manual


# ------------------------------------------------------------------------------------ not senior
#
# The sixth key: "this is not above my level". The title band and the judge's body reading each hold
# a lead they read as senior, and either can be wrong about one posting. It moves the lead by
# withdrawing those two readings for this job alone (`delivery_queries._queue_row`), so every other
# hold still applies and the page, the folders and the run agree without a second rule. It writes no
# verdict and no disposition. `queue.not_senior.<job_id>` -> the ISO-8601 instant it was said.

NOT_SENIOR_KEY_PREFIX = "queue.not_senior."


def _not_senior_key(job_id: int) -> str:
    return f"{NOT_SENIOR_KEY_PREFIX}{job_id}"


def mark_job_not_senior(conn: Connection, *, job_id: int, at: datetime) -> None:
    """Record that a job is not above the owner's level. Idempotent: a repeat re-stamps `at`."""
    set_state(conn, _not_senior_key(job_id), at.isoformat())


def unmark_job_not_senior(conn: Connection, *, job_id: int) -> None:
    """Withdraw that statement. A job never marked is a no-op, not an error."""
    conn.execute(delete(app_state).where(app_state.c.key == _not_senior_key(job_id)))


def not_senior_job_ids(conn: Connection) -> dict[int, str]:
    """job_id -> the ISO-8601 instant the owner said it is not senior. ONE statement."""
    rows = conn.execute(
        select(app_state.c.key, app_state.c.value).where(
            app_state.c.key.like(f"{NOT_SENIOR_KEY_PREFIX}%")
        )
    ).all()
    marked: dict[int, str] = {}
    for row in rows:
        suffix = str(row.key)[len(NOT_SENIOR_KEY_PREFIX) :]
        if not suffix.isdecimal():
            continue
        marked[int(suffix)] = "" if row.value is None else str(row.value)
    return marked


# ------------------------------------------------------------------------------------- follow-up
#
# The same mechanism again on a THIRD key, and the one that is not a queue exclusion: a follow-up
# is a NOTE on a lead ("look at this again on <date>"), so it moves nothing. It does not change the
# lane, the verdict, or the applied / skipped / reported state, and `queue_payload` never filters
# on it — an applied lead keeps its follow-up, which is the whole point, because an applied lead is
# exactly the one the owner follows up on.
#
# `queue.followup.<job_id>` -> an ISO-8601 DATE (`YYYY-MM-DD`), not an instant. A follow-up is a
# day on a wall calendar rather than a moment, and storing an instant would force every reader to
# re-answer "in which zone" (see `delivery/api.local_today`).

FOLLOWUP_KEY_PREFIX = "queue.followup."


def _followup_key(job_id: int) -> str:
    return f"{FOLLOWUP_KEY_PREFIX}{job_id}"


def set_job_followup(conn: Connection, *, job_id: int, on: date) -> None:
    """Pin a follow-up date to a job. Idempotent: a repeat replaces the date."""
    set_state(conn, _followup_key(job_id), on.isoformat())


def clear_job_followup(conn: Connection, *, job_id: int) -> None:
    """Drop a job's follow-up. A job that had none is a no-op, not an error."""
    conn.execute(delete(app_state).where(app_state.c.key == _followup_key(job_id)))


def followup_job_dates(conn: Connection) -> dict[int, str]:
    """job_id -> the ISO-8601 date it is to be looked at again, for every job carrying one.

    ONE statement for the whole set, with the same prefix-scoping and `isdecimal` guard the two
    readers above use — see `skipped_job_ids` for why each of those matters.

    Unlike skip and report, the VALUE is the state here rather than a timestamp beside it, so a
    value that does not parse as a date is dropped the same way a non-integer suffix is: a
    hand-edited row must not reach the wire claiming to be a date the client can render.
    """
    rows = conn.execute(
        select(app_state.c.key, app_state.c.value).where(
            app_state.c.key.like(f"{FOLLOWUP_KEY_PREFIX}%")
        )
    ).all()
    follow_ups: dict[int, str] = {}
    for row in rows:
        suffix = str(row.key)[len(FOLLOWUP_KEY_PREFIX) :]
        if not suffix.isdecimal() or row.value is None:
            continue
        try:
            on = date.fromisoformat(str(row.value))
        except ValueError:
            continue
        follow_ups[int(suffix)] = on.isoformat()
    return follow_ups
