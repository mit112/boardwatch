"""boardwatch notify (P5): push NEW matching postings to enabled channels.

Sibling of `digest`, but it does network I/O, so it must NEVER hold the SQLite write lock
across delivery. Three phases: (1) READ matches on a short plain connection; (2) DELIVER with
NO transaction open (a slow webhook can't block a concurrent scan/digest); (3) ADVANCE the
cursor under a tiny own IMMEDIATE transaction. The cursor advances to max_event_id when at least one
channel delivered OR when there were new events but no matches (mark them seen so they are not
re-scanned forever). It does NOT advance when matches exist but went undelivered (no channels /
all failed), so the next run retries. No --peek (a deliver-but-don't-advance mode re-delivers
on every run — a footgun); --dry-run renders without sending or advancing. Exactly-once is not
achievable (a crash after a POST but before the advance re-notifies next run) — same honest
caveat `digest`/`app_state` document."""

from __future__ import annotations

import sys

import typer
from rich.console import Console
from sqlalchemy import Engine

from boardwatch.cli.context import AppContext, build_context
from boardwatch.cli.run_cmd import DEFAULT_OUT_ROOT
from boardwatch.core.settings import Settings
from boardwatch.delivery.api import ApiContext, queue_payload
from boardwatch.delivery.queue import DEFAULT_QUEUE_ROOT
from boardwatch.notify.channel import Channel
from boardwatch.notify.desktop import DesktopChannel
from boardwatch.notify.dispatch import dispatch
from boardwatch.notify.webhook import WebhookChannel, build_payload
from boardwatch.rank.heuristic import profile_view_from_row
from boardwatch.rank.job_tiers import Tier
from boardwatch.rank.title_band import load_entry_tier
from boardwatch.reports.notify import NotifyResult, select_new_matches
from boardwatch.store.app_state import (
    add_gold_told,
    get_gold_told,
    get_notify_cursor,
    set_notify_cursor,
)
from boardwatch.store.db import write_connection
from boardwatch.store.queries import get_profile

console = Console()


def _render(result: NotifyResult) -> None:
    console.print(f"{len(result.items)} new match(es):")
    for i in result.items:
        line = f"  #{i.posting_id} {i.title} — {i.company} ({i.score:.2f})"
        console.print(line + (f" {i.url}" if i.url else ""))


def _build_channels(settings: Settings, result: NotifyResult) -> list[Channel]:
    channels: list[Channel] = []
    if settings.notify.webhook_enabled:
        payload = build_payload(result.items, result.since_event_id, result.max_event_id)
        channels.append(WebhookChannel(payload=payload))
    if settings.notify.desktop_enabled:
        channels.append(DesktopChannel())
    return channels


def _advance(engine: Engine, event_id: int) -> None:
    """Advance the notify cursor under a tiny own transaction (no I/O held under the lock)."""
    with write_connection(engine) as conn:
        try:
            set_notify_cursor(conn, event_id)  # monotonic guard re-reads current
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _notify_gold(app_ctx: AppContext, *, dry_run: bool) -> None:
    """One desktop message for each gold job (D-826) the user was never told about.

    Gold is read from `queue_payload`, the list the page shows, so the two cannot disagree. The
    first use sends nothing: it takes the gold jobs already listed as known. A job is recorded only
    once its message went out, so a failed one is sent by the next run.
    """
    settings = app_ctx.settings
    if not settings.notify.desktop_enabled and not dry_run:
        console.print("run `boardwatch config set notify.desktop_enabled true` first")
        raise typer.Exit(code=1)
    api_ctx = ApiContext(
        settings=settings,
        out_root=DEFAULT_OUT_ROOT.expanduser().resolve(),
        queue_root=DEFAULT_QUEUE_ROOT.expanduser().resolve(),
        owner_name="",  # only a download's file name reads it
        platform=sys.platform,
    )
    with app_ctx.engine.connect() as conn:
        payload = queue_payload(conn, api_ctx)
        told = get_gold_told(conn)
    if (problem := payload["job_tiers"]["problem"]) is not None:
        console.print(problem, markup=False)
        raise typer.Exit(code=1)
    # One ad found twice is one message, for every job that carries it.
    ads: dict[tuple[str, str], list[int]] = {}
    for row in [*payload["rows"], *payload["manual"]]:
        tier = (row.get("job_tier") or {}).get("tier")
        if tier == Tier.GOLD and row["job_id"] not in (told or ()):
            ads.setdefault((row["title"].strip(), row["company"].strip()), []).append(row["job_id"])
    sent: list[int] = []
    failed = False
    channel = DesktopChannel()
    for (title, company), job_ids in ads.items():
        console.print(f"  {title} at {company}", markup=False)
        if told is None or dry_run:
            sent += job_ids
            continue
        result = channel.send(f"{title} at {company}", title="New gold job")
        if result.ok:
            sent += job_ids
        else:
            failed = True
            console.print(f"  not sent: {result.detail}", markup=False)
    if dry_run:
        console.print(f"dry run: {len(ads)} gold job(s) not told yet, nothing sent")
        return
    if sent or told is None:
        with write_connection(app_ctx.engine) as conn:
            add_gold_told(conn, sent)
            conn.commit()
    if told is None:
        console.print(f"{len(ads)} gold job(s) on the list already; you will be told of new ones")
    else:
        console.print(f"{len(ads)} new gold job(s)")
    if failed:
        raise typer.Exit(code=1)


def notify(
    ctx: typer.Context,
    gold: bool = typer.Option(
        False, "--gold", help="Send one desktop message for each new gold job on your list instead."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show what would be sent; deliver nothing; do not advance."
    ),
) -> None:
    """Notify enabled channels of new postings that match your profile since last notify."""
    app_ctx = build_context(ctx.obj)
    if gold:
        _notify_gold(app_ctx, dry_run=dry_run)
        return

    # Phase 1: READ (short, plain connection — no long-held lock).
    with app_ctx.engine.connect() as conn:
        profile_row = get_profile(conn)
        if profile_row is None:
            console.print("no profile yet — run `boardwatch init` first")
            raise typer.Exit(code=1)
        profile = profile_view_from_row(
            profile_row, load_entry_tier(app_ctx.settings.config_dir, profile_row)
        )
        since = get_notify_cursor(conn)
        result = select_new_matches(conn, since, profile, app_ctx.settings)

    # Phase 2: DECIDE / DELIVER (no transaction open).
    if result.is_empty:
        # Advance past non-matching new events so they are not re-scanned every run.
        if result.max_event_id > since and not dry_run:
            _advance(app_ctx.engine, result.max_event_id)
        console.print("no new matches since last notify")
        return
    if dry_run:
        _render(result)
        console.print("dry run — nothing sent, cursor unchanged")
        return
    channels = _build_channels(app_ctx.settings, result)
    if not channels:
        console.print(
            "no channels enabled — run `boardwatch config set notify.webhook_enabled true` "
            "(and set BOARDWATCH_NOTIFY_WEBHOOK_URL) or notify.desktop_enabled true"
        )
        return  # matches undelivered → do NOT advance
    outcome = dispatch(result.items, channels)  # network POST / osascript here, no lock held
    for r in outcome.results:
        console.print(f"  {r.channel}: {'ok' if r.ok else 'failed'} — {r.detail}")

    # Phase 3: ADVANCE (short own tx) only if something actually reached a channel.
    if outcome.any_delivered:
        _advance(app_ctx.engine, result.max_event_id)
