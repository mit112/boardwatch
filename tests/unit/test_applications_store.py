from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, insert

from boardwatch.core.clock import utcnow
from boardwatch.store.applications import (
    create_application,
    get_application,
    get_application_events,
    get_applications,
    set_application_status,
)
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.tables import jobs


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path)
    ensure_schema(eng)
    return eng


@pytest.fixture()
def job_id(engine: Engine) -> int:
    with engine.begin() as conn:
        return int(conn.execute(insert(jobs).values(created_at=utcnow())).inserted_primary_key[0])


def test_create_logs_initial_event_and_assigns_attempt_one(engine, job_id):
    with engine.begin() as conn:
        app_id = create_application(conn, job_id=job_id)
    with engine.connect() as conn:
        app = get_application(conn, app_id)
        events = get_application_events(conn, app_id)
    assert app.attempt_no == 1
    assert app.status == "interested"
    assert [e.event_type for e in events] == ["created"]
    assert events[0].to_status == "interested"


def test_correcting_an_entry_as_an_answer_keeps_the_entry_date(engine, job_id):
    """Entered `rejected` on day 0, corrected to `applied` on day 5: `submitted_at` is day 0
    (the entry date `reports.outcomes.cycle` rewrites the entry at), not the correction date.
    Mutation watched failing: stamping the correction date (day 5)."""
    day0 = datetime(2026, 10, 1, 12, 0)
    day5 = day0 + timedelta(days=5)
    with engine.begin() as conn:
        app_id = create_application(conn, job_id=job_id, status="rejected", source="user",
                                    occurred_at=day0)
        set_application_status(conn, application_id=app_id, to_status="applied", source="user",
                               occurred_at=day5)
    with engine.connect() as conn:
        app = get_application(conn, app_id)
        events = get_application_events(conn, app_id)
    assert app.status == "applied"
    assert app.submitted_at == day0
    assert events[-1].occurred_at == day5


def test_a_plain_applied_entry_keeps_its_whole_date(engine, job_id):
    """Control: an application that entered as `applied` (as an import dated day 0, then
    rejected) keeps day 0 across a later correction of that rejection. Mutation watched
    failing: re-stamping the correction date."""
    day0 = datetime(2026, 10, 1, 12, 0)
    day5 = day0 + timedelta(days=5)
    day8 = day0 + timedelta(days=8)
    with engine.begin() as conn:
        app_id = create_application(conn, job_id=job_id, status="applied", source="import",
                                    occurred_at=day0)
        set_application_status(conn, application_id=app_id, to_status="rejected", source="user",
                               occurred_at=day5)
        set_application_status(conn, application_id=app_id, to_status="applied", source="user",
                               occurred_at=day8)
    with engine.connect() as conn:
        app = get_application(conn, app_id)
    assert app.status == "applied"
    assert app.submitted_at == day0


def test_an_undated_import_corrected_keeps_the_correction_date(engine, job_id):
    """Control: an undated import (its created event stamped at the row's `created_at`) stamped
    at the correction date, exactly as before this change. Mutation watched failing: stamping
    the entry (import) date."""
    day5 = datetime(2026, 10, 6, 12, 0)
    with engine.begin() as conn:
        app_id = create_application(conn, job_id=job_id, status="rejected", source="import")
        set_application_status(conn, application_id=app_id, to_status="applied", source="user",
                               occurred_at=day5)
    with engine.connect() as conn:
        app = get_application(conn, app_id)
    assert app.status == "applied"
    assert app.submitted_at == day5


def test_a_mid_cycle_correction_keeps_the_submission_date(engine, job_id):
    """Control: entered `applied` on day 0, rejected on day 3, corrected back on day 5: the
    submission date is untouched. Mutation watched failing: stamping any move into applied
    from an answer."""
    day0 = datetime(2026, 10, 1, 12, 0)
    day3 = day0 + timedelta(days=3)
    day5 = day0 + timedelta(days=5)
    with engine.begin() as conn:
        app_id = create_application(conn, job_id=job_id, status="applied", source="user",
                                    occurred_at=day0)
        set_application_status(conn, application_id=app_id, to_status="rejected", source="user",
                               occurred_at=day3)
        set_application_status(conn, application_id=app_id, to_status="applied", source="user",
                               occurred_at=day5)
    with engine.connect() as conn:
        app = get_application(conn, app_id)
    assert app.status == "applied"
    assert app.submitted_at == day0


def test_reapplication_increments_attempt_no(engine, job_id):
    with engine.begin() as conn:
        create_application(conn, job_id=job_id)
        second = create_application(conn, job_id=job_id)
    with engine.connect() as conn:
        assert get_application(conn, second).attempt_no == 2      # UNIQUE(job_id, attempt_no)
        assert len(get_applications(conn, job_id)) == 2


def test_status_change_logs_from_to_and_sets_submitted(engine, job_id):
    with engine.begin() as conn:
        app_id = create_application(conn, job_id=job_id)
    with engine.begin() as conn:
        set_application_status(conn, application_id=app_id, to_status="applied", source="user")
    with engine.connect() as conn:
        app = get_application(conn, app_id)
        last = get_application_events(conn, app_id)[-1]
    assert app.status == "applied"
    assert app.submitted_at is not None
    assert (last.from_status, last.to_status) == ("interested", "applied")


def test_application_events_are_immutable(engine, job_id):
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError
    with engine.begin() as conn:
        app_id = create_application(conn, job_id=job_id)
    with engine.begin() as conn, pytest.raises(IntegrityError):
        conn.execute(text("UPDATE application_events SET note='x' WHERE application_id=:a"),
                     {"a": app_id})
