"""T401: a lead names the OTHER jobs at its employer the owner applied to in the last 30 days.

"The same employer" is the grouping the company hiring view (T308) uses: a job belongs to the
company of its newest posting. A job whose posting has a byte-identical body to the lead's is left
out, because `applied_identical_jd` (T125) already names it. Only an application in
`APPLIED_STATUSES` with a submission date counts, so `interested` and an undone (`withdrawn`)
attempt do not. A note, never a hold (D-731).

Seeding is `test_web_server`'s own `_deliver` and `_undelivered`, as the T125 tests do. Dates are
whole days from the real clock because the payload reads `utcnow()`; 29 and 31 days sit a full day
either side of the edge, so the clock moving between seeding and reading cannot flip either.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Connection, Engine, select, update

from boardwatch.core.clock import utcnow
from boardwatch.core.settings import load_settings
from boardwatch.delivery.api import ApiContext, detail_payload, queue_payload
from boardwatch.store.applications import (
    ApplicationStatus,
    create_application,
    set_application_status,
)
from boardwatch.store.db import ensure_schema, get_engine
from boardwatch.store.tables import applications, postings
from tests.unit.test_web_server import _deliver, _undelivered

KEY = "company_recent_applications"


@pytest.fixture(autouse=True)
def _scratch_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("BOARDWATCH_DATA_DIR", str(tmp_path / "data"))


@pytest.fixture()
def engine(tmp_path: Path) -> Engine:
    eng = get_engine(tmp_path / "data")
    ensure_schema(eng)
    return eng


@pytest.fixture()
def ctx(tmp_path: Path) -> ApiContext:
    (tmp_path / "out").mkdir()
    (tmp_path / "queue").mkdir()
    return ApiContext(
        settings=load_settings(),
        out_root=(tmp_path / "out").resolve(),
        queue_root=(tmp_path / "queue").resolve(),
        owner_name="Example Owner",
        platform="darwin",
    )


def _company_of(conn: Connection, posting_id: int) -> int:
    return int(
        conn.execute(select(postings.c.company_id).where(postings.c.id == posting_id)).scalar_one()
    )


def _sibling(
    conn: Connection,
    lead: int,
    key: str,
    *,
    title: str,
    days_ago: float,
    status: ApplicationStatus = "applied",
    same_company: bool = True,
    same_body: bool = False,
) -> int:
    """Another job, applied to `days_ago`, moved to the lead's company and/or body. Its job id."""
    job = _undelivered(conn, key, title=title)
    values: dict[str, Any] = {}
    if same_company:
        values["company_id"] = _company_of(conn, lead)
    if same_body:
        values["content_hash"] = conn.execute(
            select(postings.c.content_hash).where(postings.c.id == lead)
        ).scalar_one()
    if values:
        conn.execute(update(postings).where(postings.c.job_id == job).values(**values))
    create_application(
        conn, job_id=job, status=status, occurred_at=utcnow() - timedelta(days=days_ago)
    )
    return job


def _lead(conn: Connection) -> int:
    lead, _ = _deliver(conn, "lead", title="Backend Engineer")
    return lead


def _row(engine: Engine, ctx: ApiContext, posting_id: int) -> dict[str, Any]:
    with engine.connect() as conn:
        payload = queue_payload(conn, ctx)
    served = [r for r in payload["rows"] + payload["review"] if r["posting_id"] == posting_id]
    assert len(served) == 1, "the lead must be served for its note to mean anything"
    row: dict[str, Any] = served[0]
    return row


def _jobs(entries: list[dict[str, Any]]) -> list[int]:
    return [e["job_id"] for e in entries]


def _day(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


def test_29_days_is_listed_and_31_days_is_not(engine: Engine, ctx: ApiContext) -> None:
    with engine.begin() as conn:
        lead = _lead(conn)
        inside = _sibling(conn, lead, "inside", title="Platform Engineer", days_ago=29)
        _sibling(conn, lead, "outside", title="Data Engineer", days_ago=31)
    entries = _row(engine, ctx, lead)[KEY]
    assert _jobs(entries) == [inside]
    (entry,) = entries
    assert entry["title"] == "Platform Engineer"
    assert entry["status"] == "applied"
    age = utcnow() - _day(entry["applied_at"]).replace(tzinfo=None)
    assert timedelta(days=28, hours=23) < age < timedelta(days=29, hours=1)


def test_most_recent_first(engine: Engine, ctx: ApiContext) -> None:
    with engine.begin() as conn:
        lead = _lead(conn)
        older = _sibling(conn, lead, "older", title="Data Engineer", days_ago=20)
        newer = _sibling(conn, lead, "newer", title="ML Engineer", days_ago=2)
    assert _jobs(_row(engine, ctx, lead)[KEY]) == [newer, older]


def test_an_identical_jd_twin_is_left_to_the_twin_note(engine: Engine, ctx: ApiContext) -> None:
    """Mutation watched failing: twins not excluded (the twin job is listed in both notes)."""
    with engine.begin() as conn:
        lead = _lead(conn)
        twin = _sibling(conn, lead, "twin", title="Backend Engineer", days_ago=3, same_body=True)
        other = _sibling(conn, lead, "other", title="Data Engineer", days_ago=4)
    row = _row(engine, ctx, lead)
    assert len(row["applied_identical_jd"]) == 1, "the twin must be the twin note's to name"
    assert _jobs(row[KEY]) == [other]
    assert twin not in _jobs(row[KEY])


@pytest.mark.parametrize("status", ["interested", "withdrawn"])
def test_an_attempt_that_is_not_an_application_does_not_count(
    engine: Engine, ctx: ApiContext, status: ApplicationStatus
) -> None:
    with engine.begin() as conn:
        lead = _lead(conn)
        _sibling(conn, lead, "not-applied", title="Data Engineer", days_ago=1, status=status)
    assert _row(engine, ctx, lead)[KEY] == []


def test_an_undone_application_does_not_count(engine: Engine, ctx: ApiContext) -> None:
    """Applied, then undone in the viewer: the attempt now reads `withdrawn`."""
    with engine.begin() as conn:
        lead = _lead(conn)
        job = _sibling(conn, lead, "undone", title="Data Engineer", days_ago=1)
        app_id = conn.execute(
            select(applications.c.id).where(applications.c.job_id == job)
        ).scalar_one()
        set_application_status(conn, application_id=app_id, to_status="withdrawn", source="web")
    assert _row(engine, ctx, lead)[KEY] == []


def test_another_employers_application_is_not_listed(engine: Engine, ctx: ApiContext) -> None:
    with engine.begin() as conn:
        lead = _lead(conn)
        _sibling(conn, lead, "elsewhere", title="Data Engineer", days_ago=1, same_company=False)
    assert _row(engine, ctx, lead)[KEY] == []


def test_a_job_belongs_to_the_company_of_its_newest_posting(
    engine: Engine, ctx: ApiContext
) -> None:
    """The T308 grouping: a job whose NEWEST posting is at the lead's company counts there, even
    though an older posting of the same job sits at another company."""
    with engine.begin() as conn:
        lead = _lead(conn)
        moved = _sibling(conn, lead, "moved", title="Data Engineer", days_ago=1)
        # The job's first posting goes to another employer; a NEWER posting (a higher id) of the
        # same job sits at the lead's employer.
        conn.execute(
            update(postings)
            .where(postings.c.job_id == moved)
            .values(company_id=_company_of(conn, _undelivered_posting(conn, "old-home")))
        )
        newer, _ = _deliver(conn, "moved-newer", title="Data Engineer II", job_id=moved)
        conn.execute(
            update(postings)
            .where(postings.c.id == newer)
            .values(company_id=_company_of(conn, lead))
        )
    entries = _row(engine, ctx, lead)[KEY]
    assert _jobs(entries) == [moved]
    assert entries[0]["title"] == "Data Engineer II", "the newest posting names the role"


def _undelivered_posting(conn: Connection, key: str) -> int:
    job = _undelivered(conn, key)
    return int(conn.execute(select(postings.c.id).where(postings.c.job_id == job)).scalar_one())


def test_the_pane_says_the_same_and_never_names_the_leads_own_job(
    engine: Engine, ctx: ApiContext
) -> None:
    with engine.begin() as conn:
        lead = _lead(conn)
        other = _sibling(conn, lead, "other", title="Data Engineer", days_ago=5)
    expected = _row(engine, ctx, lead)[KEY]
    with engine.connect() as conn:
        detail = detail_payload(conn, ctx, lead)
    assert detail is not None
    assert detail["row"][KEY] == expected
    # Applied to the lead itself: the pane still serves it, and must not list it as "another role".
    with engine.begin() as conn:
        lead_job = conn.execute(
            select(postings.c.job_id).where(postings.c.id == lead)
        ).scalar_one()
        create_application(conn, job_id=lead_job, status="applied", occurred_at=utcnow())
    with engine.connect() as conn:
        detail = detail_payload(conn, ctx, lead)
    assert detail is not None
    assert _jobs(detail["row"][KEY]) == [other]


def test_no_applications_is_an_empty_list_never_absent(engine: Engine, ctx: ApiContext) -> None:
    with engine.begin() as conn:
        lead = _lead(conn)
    assert _row(engine, ctx, lead)[KEY] == []
