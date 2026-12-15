"""track is the funnel surface. It records what the user did; it never applies for them."""

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from boardwatch.cli.app import app
from boardwatch.store.applications import (
    MarkOutcome,
    create_application,
    get_application,
    get_application_events,
    mark_job_applied,
    set_application_status,
)
from boardwatch.store.db import get_engine
from boardwatch.store.funnel_queries import job_id_for_posting, list_funnel
from boardwatch.store.queries import current_posting_versions
from boardwatch.store.tables import applications

runner = CliRunner()


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("BOARDWATCH_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return tmp_path / "data"


def _run(data_dir: Path, args: list[str]):
    return runner.invoke(app, ["--data-dir", str(data_dir), *args])


def _funnel(data_dir: Path, status: str | None = None):
    with get_engine(data_dir).connect() as conn:
        return list_funnel(conn, status=status)


def _first_posting_id(data_dir: Path, seeded_events) -> int:
    """The `alpha` posting id, looked up rather than assumed."""
    return seeded_events(data_dir).posting_ids["alpha"]


def test_add_starts_tracking_at_interested(env: Path, seeded_events) -> None:
    posting_id = _first_posting_id(env, seeded_events)
    result = _run(env, ["track", "add", str(posting_id)])
    assert result.exit_code == 0
    rows = _funnel(env)
    assert len(rows) == 1
    assert rows[0].status == "interested"
    assert rows[0].title == "alpha"


def test_add_accepts_an_explicit_status(env: Path, seeded_events) -> None:
    posting_id = _first_posting_id(env, seeded_events)
    assert _run(env, ["track", "add", str(posting_id), "--status", "applied"]).exit_code == 0
    rows = _funnel(env)
    assert rows[0].status == "applied"
    assert rows[0].submitted_at is not None


def test_add_rejects_an_unknown_posting(env: Path, seeded_events) -> None:
    seeded_events(env)
    result = _run(env, ["track", "add", "9999"])
    assert result.exit_code != 0
    assert "no posting 9999" in result.stdout


def test_add_rejects_an_invalid_status(env: Path, seeded_events) -> None:
    posting_id = _first_posting_id(env, seeded_events)
    result = _run(env, ["track", "add", str(posting_id), "--status", "hired"])
    assert result.exit_code != 0
    assert "hired" in result.stderr


def test_add_links_the_postings_current_version(env: Path, seeded_events) -> None:
    """A4: track add resolves the posting's current posting_version_id into the application."""
    seed = seeded_events(env)
    posting_id = seed.posting_ids["alpha"]
    assert _run(env, ["track", "add", str(posting_id)]).exit_code == 0
    with get_engine(env).connect() as conn:
        job_id = job_id_for_posting(conn, posting_id)
        assert job_id is not None
        version_id = current_posting_versions(conn, [posting_id])[posting_id].posting_version_id
        linked = int(
            conn.execute(
                select(applications.c.posting_version_id).where(applications.c.job_id == job_id)
            ).scalar_one()
        )
    assert linked == version_id


def test_re_add_reports_the_existing_application_without_writing(
    env: Path, seeded_events
) -> None:
    """A7: a plain re-add must not fork the funnel; it reports the existing application."""
    posting_id = _first_posting_id(env, seeded_events)
    assert _run(env, ["track", "add", str(posting_id)]).exit_code == 0
    app_id = _funnel(env)[0].application_id
    again = _run(env, ["track", "add", str(posting_id)])
    assert again.exit_code == 0
    assert str(app_id) in again.stdout
    rows = _funnel(env)
    assert len(rows) == 1
    assert rows[0].application_id == app_id
    assert rows[0].attempt_no == 1


def test_new_attempt_increments_attempt_no(env: Path, seeded_events) -> None:
    """A7: --new-attempt is the explicit way to start a fresh attempt on a tracked job."""
    posting_id = _first_posting_id(env, seeded_events)
    assert _run(env, ["track", "add", str(posting_id)]).exit_code == 0
    assert _run(env, ["track", "add", str(posting_id), "--new-attempt"]).exit_code == 0
    rows = _funnel(env)
    assert sorted(r.attempt_no for r in rows) == [1, 2]
    assert len({r.application_id for r in rows}) == 2


def test_status_moves_the_application_and_ledgers_it(env: Path, seeded_events) -> None:
    posting_id = _first_posting_id(env, seeded_events)
    assert _run(env, ["track", "add", str(posting_id)]).exit_code == 0
    app_id = _funnel(env)[0].application_id
    assert _run(env, ["track", "status", str(app_id), "applied"]).exit_code == 0
    assert _funnel(env)[0].status == "applied"
    log = _run(env, ["track", "log", str(app_id)])
    assert "interested" in log.stdout
    assert "applied" in log.stdout


def test_status_rejects_an_unknown_application(env: Path) -> None:
    result = _run(env, ["track", "status", "77", "applied"])
    assert result.exit_code != 0
    assert "no application 77" in result.stdout


def test_status_records_a_note(env: Path, seeded_events) -> None:
    posting_id = _first_posting_id(env, seeded_events)
    assert _run(env, ["track", "add", str(posting_id)]).exit_code == 0
    app_id = _funnel(env)[0].application_id
    assert _run(
        env, ["track", "status", str(app_id), "interviewing", "--note", "phone screen booked"]
    ).exit_code == 0
    log = _run(env, ["track", "log", str(app_id)])
    # The note is rendered in full; the boxed table wraps it across lines at 80 columns.
    assert "phone screen" in log.stdout
    assert "booked" in log.stdout


def test_status_at_dates_the_move_and_refuses_a_future_day(env: Path, seeded_events) -> None:
    """T397: `--at` dates the event; a day after today is refused and writes nothing."""
    posting_id = _first_posting_id(env, seeded_events)
    assert _run(env, ["track", "add", str(posting_id)]).exit_code == 0
    app_id = _funnel(env)[0].application_id
    today = date.today()
    future = _run(env, ["track", "status", str(app_id), "applied", "--at",
                        (today + timedelta(days=3)).isoformat()])
    assert future.exit_code == 1 and "in the future" in future.stdout
    assert _funnel(env)[0].status == "interested"
    bad_stage = _run(env, ["track", "status", str(app_id), "interviewing", "--stage", "lunch"])
    assert bad_stage.exit_code == 1 and "stage must be one of" in bad_stage.stdout

    earlier = (today - timedelta(days=4)).isoformat()
    assert _run(env, ["track", "status", str(app_id), "applied", "--at", earlier]).exit_code == 0
    row = _funnel(env)[0]
    assert row.status == "applied"
    assert row.submitted_at.replace(tzinfo=UTC).astimezone().date().isoformat() == earlier


def test_list_filters_by_status(env: Path, seeded_events) -> None:
    seed = seeded_events(env)
    alpha, beta = seed.posting_ids["alpha"], seed.posting_ids["beta"]
    assert _run(env, ["track", "add", str(alpha)]).exit_code == 0
    assert _run(env, ["track", "add", str(beta), "--status", "applied"]).exit_code == 0
    applied = _run(env, ["track", "list", "--status", "applied"])
    assert "beta" in applied.stdout
    assert "alpha" not in applied.stdout


def test_list_is_empty_before_anything_is_tracked(env: Path) -> None:
    result = _run(env, ["track", "list"])
    assert result.exit_code == 0
    assert "nothing tracked yet" in result.stdout


def test_a_closed_posting_can_still_be_tracked(env: Path, seeded_events) -> None:
    """epsilon is seeded closed. Tracking is about your funnel, not the board's state."""
    seed = seeded_events(env)
    result = _run(env, ["track", "add", str(seed.posting_ids["epsilon"])])
    assert result.exit_code == 0
    assert _funnel(env)[0].title == "epsilon"


# ------------------------------------------------------------------------------------------
# track revert: the CLI Undo of a withdrawal (group D follow-up 12, "the CLI has no revert")
# ------------------------------------------------------------------------------------------

# A fixed applied instant: a revert that re-stamped submitted_at would move it by days, so the
# equality below cannot pass on clock skew.
REVERT_APPLIED_AT = datetime(2026, 11, 2, 12, 0, 0)
REVERT_WITHDRAWN_AT = REVERT_APPLIED_AT + timedelta(days=1)


def _withdrawn_application(env: Path, posting_id: int, *, answered: str | None = None) -> int:
    """Applied (dated), withdrawn a day later, on `posting_id`'s job. Returns the application id."""
    engine = get_engine(env)
    with engine.begin() as conn:
        job_id = job_id_for_posting(conn, posting_id)
        assert job_id is not None
        application_id = create_application(
            conn, job_id=job_id, status="interested", source="user"
        )
        set_application_status(
            conn, application_id=application_id, to_status="applied", source="user",
            occurred_at=REVERT_APPLIED_AT,
        )
        if answered is not None:
            set_application_status(
                conn, application_id=application_id, to_status=answered,  # type: ignore[arg-type]
                source="user",
            )
        set_application_status(
            conn, application_id=application_id, to_status="withdrawn", source="user",
            occurred_at=REVERT_WITHDRAWN_AT,
        )
    return application_id


def _snapshot(env: Path, application_id: int):
    with get_engine(env).connect() as conn:
        app = get_application(conn, application_id)
        assert app is not None
        events = [
            (e.event_type, e.from_status, e.to_status, e.source, e.detail_json)
            for e in get_application_events(conn, application_id)
        ]
    return app.status, app.submitted_at, events


def test_revert_restores_the_withdrawal_and_keeps_the_submission_date(
    env: Path, seeded_events
) -> None:
    posting_id = _first_posting_id(env, seeded_events)
    application_id = _withdrawn_application(env, posting_id)

    result = _run(env, ["track", "revert", str(posting_id)])

    assert result.exit_code == 0, result.output
    status, submitted_at, events = _snapshot(env, application_id)
    assert status == "applied"
    assert submitted_at == REVERT_APPLIED_AT
    # The last event is the web Undo's own shape: from withdrawn, marked a revert, no `sent`.
    assert events[-1] == (
        "status_change", "withdrawn", "applied", "user", {"revert": True},
    )


def test_revert_equals_the_web_undo_on_identical_fixtures(env: Path, seeded_events) -> None:
    """Group D follow-up 12, acceptance: the CLI revert and the web Undo (`/api/queue/<id>/
    reapplied`, i.e. `mark_job_applied(revert=True)`) produce the same status, `submitted_at`
    and event log from the same starting state. `source` is the one named difference (the
    caller's own surface, on every track/web pair), so it is the one field not compared."""
    posting_id = _first_posting_id(env, seeded_events)
    application_id = _withdrawn_application(env, posting_id)

    assert _run(env, ["track", "revert", str(posting_id)]).exit_code == 0
    cli_path = _snapshot(env, application_id)

    # Rewind the one status_change the CLI wrote and take the web path instead.
    engine = get_engine(env)
    with engine.begin() as conn:
        current = get_application(conn, application_id)
        assert current is not None
        set_application_status(
            conn, application_id=application_id, to_status="withdrawn", source="web",
        )
        web_result = mark_job_applied(
            conn, posting_id=posting_id, source="web", revert=True
        )
    assert web_result.outcome is MarkOutcome.TRANSITIONED
    web_path = _snapshot(env, application_id)

    def scrub(events):
        return [
            (kind, frm, to, detail) for kind, frm, to, _source, detail in events
        ]

    assert cli_path[0] == web_path[0] == "applied"
    assert cli_path[1] == web_path[1] == REVERT_APPLIED_AT
    # The web path's log carries the CLI's revert event and the rewind withdrawal on top of
    # the shared prefix; the revert event itself -- the last row, source aside -- is
    # identical on both paths.
    assert scrub(cli_path[2])[-1] == scrub(web_path[2])[-1] == (
        "status_change", "withdrawn", "applied", {"revert": True},
    )
    assert scrub(cli_path[2])[:-1] == scrub(web_path[2])[: len(cli_path[2]) - 1]


@pytest.mark.parametrize("answered", ["interviewing", "offer", "rejected"])
def test_revert_restores_the_answer_the_withdrawal_left(
    env: Path, seeded_events, answered: str
) -> None:
    """Undo puts back the status the withdrawal took it from, not always `applied`."""
    posting_id = _first_posting_id(env, seeded_events)
    application_id = _withdrawn_application(env, posting_id, answered=answered)

    result = _run(env, ["track", "revert", str(posting_id)])

    assert result.exit_code == 0, result.output
    status, submitted_at, events = _snapshot(env, application_id)
    assert status == answered
    assert submitted_at == REVERT_APPLIED_AT
    assert events[-1][1:3] == ("withdrawn", answered)
    assert events[-1][4] == {"revert": True}


def test_revert_is_refused_and_writes_nothing_when_nothing_is_withdrawn(
    env: Path, seeded_events
) -> None:
    """A live `applied` attempt has no withdrawal to undo: refused, non-zero, no new event."""
    posting_id = _first_posting_id(env, seeded_events)
    assert _run(env, ["track", "add", str(posting_id), "--status", "applied"]).exit_code == 0
    application_id = _funnel(env)[0].application_id
    before = _snapshot(env, application_id)

    result = _run(env, ["track", "revert", str(posting_id)])

    assert result.exit_code != 0
    assert "nothing to revert" in result.stdout
    assert _snapshot(env, application_id) == before


def test_revert_is_refused_for_an_interested_attempt(env: Path, seeded_events) -> None:
    posting_id = _first_posting_id(env, seeded_events)
    assert _run(env, ["track", "add", str(posting_id)]).exit_code == 0
    application_id = _funnel(env)[0].application_id
    before = _snapshot(env, application_id)

    result = _run(env, ["track", "revert", str(posting_id)])

    assert result.exit_code != 0
    assert "nothing to revert" in result.stdout
    assert _snapshot(env, application_id) == before


def test_revert_is_refused_when_never_tracked(env: Path, seeded_events) -> None:
    posting_id = _first_posting_id(env, seeded_events)
    result = _run(env, ["track", "revert", str(posting_id)])
    assert result.exit_code != 0
    assert "nothing to revert" in result.stdout
    assert _funnel(env) == []


def test_revert_is_refused_for_an_unknown_posting(env: Path) -> None:
    result = _run(env, ["track", "revert", "9999"])
    assert result.exit_code != 0
    assert "no posting 9999" in result.stdout


def test_revert_help_text_is_present() -> None:
    result = runner.invoke(app, ["track", "revert", "--help"])
    assert result.exit_code == 0, result.output
    assert "Undo the latest withdrawal" in result.stdout
    assert "POSTING_ID" in result.stdout
