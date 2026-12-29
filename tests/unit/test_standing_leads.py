"""T576: `standing_leads`, the standing list and its lane and requisition copies from one read."""

from __future__ import annotations

import pytest
from sqlalchemy import Connection, Engine, insert

from boardwatch.core.identity_kinds import IDENTITY_ALGORITHM_VERSION
from boardwatch.delivery.queue import standing_queue_rows
from boardwatch.store.delivery_queries import (
    delivered_unapplied,
    lane_copy_posting_ids,
    requisition_copy_posting_ids,
    standing_leads,
)
from boardwatch.store.owner_holds import hold_job
from boardwatch.store.queue_state import mark_job_skipped
from boardwatch.store.tables import companies, posting_identities
from tests.unit.test_application_limit import (  # noqa: F401 - the last three are fixtures
    NOW,
    TWO,
    _deliver,
    _every_lead_is_cleared,
    data_dir,
    engine,
)

SILENT = "No limit here."
REQUISITION = "https://statestreet.wd1.myworkdayjobs.com/{}/job/Boston/Engineer_R-785495"


def _lane_pair(conn: Connection, body: str) -> tuple[tuple[int, int], tuple[int, int]]:
    """An employer's board lead and a lane's copy of it, each as (posting id, job id)."""
    conn.execute(insert(companies).values(
        name="Aggregated", provider="jobapps", slug="aggregated", source="user", watched=True,
    ))
    board = _deliver(conn, "Acme", age=3, body=body)
    lane = _deliver(conn, "Aggregated", age=4, body=body)
    for posting_id, _ in (board, lane):
        conn.execute(insert(posting_identities).values(
            posting_id=posting_id, kind="cross_host", identity_key="same-job",
            algorithm_version=IDENTITY_ALGORITHM_VERSION, created_at=NOW,
        ))
    return board, lane


@pytest.mark.parametrize("body", [TWO, SILENT], ids=["a-limit", "no-limit"])
@pytest.mark.parametrize("skip", [False, True], ids=["nothing-skipped", "skipped"])
def test_the_list_and_the_copies_are_what_the_two_reads_give(
    engine: Engine, body: str, skip: bool  # noqa: F811
) -> None:
    """Skipped: the requisition's holder, whose copy is then free, and the lane's copy itself,
    which is off the list and still named a copy."""
    with engine.begin() as conn:
        holder, holder_job = _deliver(conn, "TikTok", age=1, body=body,
                                      url=REQUISITION.format("Global"))
        copy, _ = _deliver(conn, "TikTok", age=2, body=body, url=REQUISITION.format("Campus"))
        second, _ = _deliver(conn, "TikTok", age=60, body=body)
        third, _ = _deliver(conn, "TikTok", age=90, body=body)
        (board, _), (lane, lane_job) = _lane_pair(conn, body)
        skipped = {holder_job, lane_job} if skip else set()
        for job_id in skipped:
            mark_job_skipped(conn, job_id=job_id, at=NOW)
    with engine.connect() as conn:
        rows, copies = standing_leads(conn, skipped=skipped)
        assert rows == delivered_unapplied(conn, skipped=skipped)
        assert copies == lane_copy_posting_ids(conn) | requisition_copy_posting_ids(conn)
    listed = {holder, copy, second, third, board, lane} - ({holder, lane} if skip else set())
    assert {row.posting_id for row in rows} == listed
    assert copies == ({lane} if skip else {copy, lane})
    held = {row.posting_id for row in rows if row.application_limit_reached}
    assert held == ({third} if body == TWO else set())


@pytest.mark.parametrize("body", [TWO, SILENT], ids=["a-limit", "no-limit"])
def test_an_owner_held_first_delivery_still_holds_back_the_other_copy(
    engine: Engine, body: str  # noqa: F811
) -> None:
    with engine.begin() as conn:
        _, holder_job = _deliver(conn, "TikTok", age=1, body=body,
                                 url=REQUISITION.format("Global"))
        _deliver(conn, "TikTok", age=2, body=body, url=REQUISITION.format("Campus"))
        other, _ = _deliver(conn, "TikTok", age=60, body=body)
        hold_job(conn, job_id=holder_job, reason="owner: later", at=NOW)
    with engine.connect() as conn:
        assert [row.posting_id for row in standing_queue_rows(conn)] == [other]
