"""track: your application funnel (D31).

boardwatch never submits an application. This group records what you did, so the state is
yours to advance. Every move appends an immutable application_events row, which is why
there is no edit or delete verb.
"""

from __future__ import annotations

import sys
from dataclasses import asdict
from pathlib import Path
from typing import get_args

import typer
from rich.console import Console
from rich.table import Table

from boardwatch.cli._json_out import emit_json, narrative
from boardwatch.cli.context import build_context
from boardwatch.cli.run_cmd import DEFAULT_OUT_ROOT
from boardwatch.delivery.api import ApiContext, sent_snapshot
from boardwatch.delivery.queue import DEFAULT_QUEUE_ROOT
from boardwatch.store.application_history import (
    COLUMNS,
    DEFAULT_STATUS,
    HistoryFormatError,
    ImportBucket,
    import_history,
    parse_history,
    write_import_report,
)
from boardwatch.store.applications import (
    INTERVIEW_STAGES,
    ApplicationStatus,
    MarkOutcome,
    StatusChangeError,
    create_application,
    get_application,
    get_application_events,
    get_applications,
    latest_event_at,
    mark_job_applied,
    sent_detail,
    set_application_status,
    status_change_fields,
)
from boardwatch.store.db import write_connection
from boardwatch.store.funnel_queries import job_id_for_posting, list_funnel
from boardwatch.store.jobapps_history import read_jobapps_dir
from boardwatch.store.queries import current_posting_versions

track_app = typer.Typer(no_args_is_help=True, help="Track your own applications.")
console = Console()

_STATUSES: tuple[str, ...] = get_args(ApplicationStatus)


def _validate_status(value: str) -> str:
    if value not in _STATUSES:
        raise typer.BadParameter(
            f"{value!r} is not a status. Choose one of: {', '.join(_STATUSES)}."
        )
    return value


@track_app.command("add")
def add(
    ctx: typer.Context,
    posting_id: int = typer.Argument(..., help="Posting id from `top` or `show`."),
    status: str = typer.Option("interested", "--status", help="Starting status."),
    new_attempt: bool = typer.Option(
        False, "--new-attempt", help="Start a new attempt even if the job is already tracked."
    ),
) -> None:
    """Start tracking a posting."""
    _validate_status(status)
    app_ctx = build_context(ctx.obj)
    # T385: the same snapshot of what was sent that the web mark records, read before the write
    # transaction as the web does. Against the default roots, the ones `boardwatch web` and
    # `boardwatch run` use unless told otherwise; a PDF elsewhere records why it was not read.
    sent = None
    if status == "applied":
        api_ctx = ApiContext(
            settings=app_ctx.settings,
            out_root=DEFAULT_OUT_ROOT.expanduser().resolve(),
            queue_root=DEFAULT_QUEUE_ROOT.expanduser().resolve(),
            owner_name="",
            platform=sys.platform,
        )
        with app_ctx.engine.connect() as conn:
            sent = sent_snapshot(conn, api_ctx, posting_id)
    with write_connection(app_ctx.engine) as conn, conn.begin():  # T134: read-then-write
        job_id = job_id_for_posting(conn, posting_id)
        if job_id is None:
            console.print(f"no posting {posting_id}. Run `boardwatch top` to see ids.")
            raise typer.Exit(code=1)
        existing = get_applications(conn, job_id)
        if existing and not new_attempt:
            first = existing[0]
            console.print(
                f"already tracking posting {posting_id} as application "
                f"{first.id} ({first.status})"
            )
            return
        # A4: link the posting version the application was made against.
        versions = current_posting_versions(conn, [posting_id])
        version_id = versions[posting_id].posting_version_id if posting_id in versions else None
        application_id = create_application(
            conn,
            job_id=job_id,
            posting_version_id=version_id,
            status=status,  # type: ignore[arg-type]
            source="user",
            detail=sent_detail(sent, posting_version_id=version_id),
        )
    console.print(f"tracking posting {posting_id} as application {application_id} ({status})")


@track_app.command("status")
def status_(
    ctx: typer.Context,
    application_id: int = typer.Argument(..., help="Application id from `track list`."),
    status: str = typer.Argument(..., help="New status."),
    note: str | None = typer.Option(None, "--note", help="Free-text note for the ledger."),
    at: str | None = typer.Option(
        None, "--at", help="When it happened, YYYY-MM-DD (default: now)."
    ),
    stage: str | None = typer.Option(
        None, "--stage", help=f"With interviewing: one of {', '.join(INTERVIEW_STAGES)}."
    ),
) -> None:
    """Move an application to a new status."""
    _validate_status(status)
    app_ctx = build_context(ctx.obj)
    with write_connection(app_ctx.engine) as conn, conn.begin():  # T134: read-then-write
        current = get_application(conn, application_id)
        if current is None:
            console.print(f"no application {application_id}. Run `boardwatch track list`.")
            raise typer.Exit(code=1)
        try:
            occurred_at, detail = status_change_fields(
                to_status=status, day=at, stage=stage,
                not_before=latest_event_at(conn, application_id),
            )
        except StatusChangeError as exc:
            console.print(str(exc))
            raise typer.Exit(code=1) from None
        set_application_status(
            conn,
            application_id=application_id,
            to_status=status,  # type: ignore[arg-type]
            source="user",
            note=note,
            occurred_at=occurred_at,
            detail=detail,
        )
    console.print(f"application {application_id} is now {status}")


@track_app.command("revert")
def revert(
    ctx: typer.Context,
    posting_id: int = typer.Argument(..., help="Posting id whose latest withdrawal to undo."),
) -> None:
    """Undo the latest withdrawal of a posting's application.

    The CLI reaches the store's own Undo — the same operation the review page's Undo posts --
    so the status the withdrawal left and its `submitted_at` are restored and the new event
    is marked `{"revert": true}`. Refused, writing nothing, when the job behind the posting
    has no withdrawn attempt to put back.
    """
    app_ctx = build_context(ctx.obj)
    with write_connection(app_ctx.engine) as conn, conn.begin():  # T134: read-then-write
        result = mark_job_applied(conn, posting_id=posting_id, source="user", revert=True)
        if result.outcome is MarkOutcome.NO_POSTING:
            console.print(f"no posting {posting_id}. Run `boardwatch top` to see ids.")
            raise typer.Exit(code=1)
        if result.outcome is MarkOutcome.NO_JOB:
            console.print(f"posting {posting_id} is not anchored to a job.")
            raise typer.Exit(code=1)
        if result.outcome is MarkOutcome.UNCHANGED:
            console.print(
                f"nothing to revert for posting {posting_id}: its latest application is "
                "not withdrawn."
            )
            raise typer.Exit(code=1)
        application_id = result.application_id
        if application_id is None:
            console.print(f"nothing to revert for posting {posting_id}.")
            raise typer.Exit(code=1)
        restored = get_application(conn, application_id)
        status = restored.status if restored is not None else "applied"
    console.print(f"posting {posting_id} reverted to {status}")


@track_app.command("list")
def list_(
    ctx: typer.Context,
    status: str | None = typer.Option(None, "--status", help="Show only this status."),
    as_json: bool = typer.Option(
        False, "--json", help="Emit one JSON object instead of the table."
    ),
) -> None:
    """Show your funnel, most recently touched first."""
    if status is not None:
        _validate_status(status)
    out = narrative(as_json, console)
    app_ctx = build_context(ctx.obj)
    with app_ctx.engine.connect() as conn:
        rows = list_funnel(conn, status=status)
    if not rows:
        out.print("nothing tracked yet. Add one with `boardwatch track add <posting id>`.")
    if as_json:
        emit_json({"rows": [asdict(row) for row in rows]})
        return
    if not rows:
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("App", style="dim")
    table.add_column("Posting", style="dim")
    table.add_column("Title")
    table.add_column("Company")
    table.add_column("Status")
    table.add_column("Try", style="dim")
    for row in rows:
        table.add_row(
            str(row.application_id),
            str(row.posting_id) if row.posting_id is not None else "-",
            row.title or "(posting no longer stored)",
            row.company or "-",
            row.status,
            str(row.attempt_no),
        )
    console.print(table)


_IMPORT_HELP = (
    "CSV or JSONL of prior applications, with columns "
    f"{', '.join(COLUMNS)}. A row needs a url, or both a company and a title; "
    f"status defaults to {DEFAULT_STATUS!r} and applied_at to now. A directory is read as a "
    "job-apps `_applied/` folder tree instead: one row per subfolder."
)


@track_app.command("import")
def import_(
    ctx: typer.Context,
    path: Path = typer.Argument(  # noqa: B008
        ..., exists=True, dir_okay=True, help=_IMPORT_HELP
    ),
    allow_title_match: bool = typer.Option(
        False,
        "--allow-title-match",
        help="Also match on (company, title). Weaker than the url key: one title at a large "
        "employer can cover several different requisitions, and such a row is reported "
        "'ambiguous' and written for none of them.",
    ),
    report: Path | None = typer.Option(  # noqa: B008
        None, "--report", help="Write a per-row JSONL audit here: bucket, matched key, job ids."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Match and report without writing any application."
    ),
) -> None:
    """Record applications you made elsewhere, so those roles stop re-surfacing.

    Rows are matched against the postings boardwatch holds; a role it never saw cannot be
    recorded, because an application hangs off a stored job. Nothing is dropped silently —
    every row is counted into exactly one bucket, and `--report` writes them all out.

    Re-running the same file writes nothing: a job that already carries an application is
    left alone, including one you withdrew.
    """
    try:
        rows, malformed = read_jobapps_dir(path) if path.is_dir() else parse_history(path)
    except (HistoryFormatError, UnicodeDecodeError) as exc:
        console.print(f"[red]cannot read {path}: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    app_ctx = build_context(ctx.obj)
    with app_ctx.engine.connect() as conn:
        result = import_history(
            conn, rows, malformed, allow_title_match=allow_title_match, source="import"
        )
        if not dry_run:
            conn.commit()
    counts = result.counts()
    table = Table(show_header=True, header_style="bold")
    table.add_column("Bucket")
    table.add_column("Rows", justify="right")
    for bucket in ImportBucket:
        table.add_row(str(bucket), str(counts[bucket]))
    console.print(table)
    written = sum(len(row.application_ids) for row in result.results)
    if dry_run:
        console.print(f"dry run: would write {written} application(s). Nothing was saved.")
    else:
        console.print(f"wrote {written} application(s) from {len(result.results)} row(s).")
    # Named on its own line, not left as one number in the table: a refused row is an
    # application the owner really made that went unrecorded, and only they can resolve it.
    if counts[ImportBucket.AMBIGUOUS]:
        console.print(
            f"{counts[ImportBucket.AMBIGUOUS]} row(s) matched several requisitions at one "
            "employer and were recorded against none of them. Give those rows a url to "
            "resolve them."
        )
    if report is not None:
        with report.open("w", encoding="utf-8") as stream:
            write_import_report(result.results, stream)
        console.print(f"per-row audit written to {report}")
    elif (
        counts[ImportBucket.UNMATCHED]
        or counts[ImportBucket.MALFORMED]
        or counts[ImportBucket.AMBIGUOUS]
    ):
        console.print(
            "re-run with --report <path> to see which rows did not land and why."
        )


@track_app.command("log")
def log(
    ctx: typer.Context,
    application_id: int = typer.Argument(..., help="Application id from `track list`."),
    as_json: bool = typer.Option(
        False, "--json", help="Emit one JSON object instead of the table."
    ),
) -> None:
    """Show the immutable event ledger for one application."""
    out = narrative(as_json, console)
    app_ctx = build_context(ctx.obj)
    with app_ctx.engine.connect() as conn:
        if get_application(conn, application_id) is None:
            out.print(f"no application {application_id}. Run `boardwatch track list`.")
            raise typer.Exit(code=1)
        events = get_application_events(conn, application_id)
    if as_json:
        emit_json({"rows": [dict(event._mapping) for event in events]})
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("When")
    table.add_column("Event")
    table.add_column("From")
    table.add_column("To")
    table.add_column("Note", overflow="fold")
    for event in events:
        table.add_row(
            event.occurred_at.isoformat(timespec="seconds"),
            event.event_type,
            event.from_status or "-",
            event.to_status or "-",
            event.note or "",
        )
    console.print(table)
