"""boardwatch arming — T340's arming report: for each provider with a head or window listing, how
its sweep stagger spreads the pages, and what its nightly listings cost and close before and after
it was armed (`reports/arming.py`). Nothing is armed by reading it: arming is the owner's call.

Read-only: it opens the store through `get_readonly_engine` (`mode=ro`, no `mkdir`, no WAL pragma),
so it never creates, migrates or changes a store, and an absent one is refused.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import typer
from rich.console import Console

from boardwatch.cli._json_out import narrative
from boardwatch.cli._unreadable_store import refuse_unreadable_store
from boardwatch.cli.run_cmd import DEFAULT_OUT_ROOT
from boardwatch.cli.verify_cmd import resolve_run_artifact
from boardwatch.core.clock import utcnow
from boardwatch.core.settings import load_settings
from boardwatch.reports.arming import (
    BASELINE_WEEKS,
    WEEK_NIGHTS,
    ClosureCheck,
    DeadCheck,
    FunnelNight,
    Night,
    ProviderArming,
    Stagger,
    closure_check,
    dead_check,
    funnel_night_dict,
    funnel_nights,
    funnel_run,
    nights_of,
    stagger,
    to_dict,
)
from boardwatch.scan.sweep import HEAD_SCAN_PROVIDERS
from boardwatch.store.db import db_revision, get_readonly_engine, schema_revision
from boardwatch.store.sweep_queries import (
    first_scoped_run,
    latest_complete_listings,
    nightly_runs,
    provider_runs,
    run_started_at,
    watched_boards,
)

console = Console()

#: Nights the text table prints per provider, newest last; `--json` carries every night read.
SHOWN_NIGHTS = 14


def arming(
    ctx: typer.Context,
    out_root: Path = typer.Option(  # noqa: B008
        DEFAULT_OUT_ROOT, "--out-root", help="Where runs wrote their funnel artifacts."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON instead of text."),
) -> None:
    """Whether each head-scan provider is ready to arm: its sweep stagger, and its nightly pages
    and closures before and after it was armed."""
    # T340 slice 5 (D-725, plan v2 item 8): the arming criteria. Arming stays the owner's call.
    settings = load_settings(data_dir=ctx.obj)
    out = narrative(as_json, console)
    try:
        engine = get_readonly_engine(settings.data_dir, busy_timeout_ms=settings.busy_timeout_ms)
    except FileNotFoundError:
        out.print("schema: ABSENT — run `boardwatch init` first")
        raise typer.Exit(code=1) from None
    with refuse_unreadable_store(out.print), engine.connect() as conn:
        revision = db_revision(conn)
    if revision != schema_revision():
        state = "ABSENT" if revision is None else f"STALE (db={revision}, code={schema_revision()})"
        out.print(f"schema: {state} — run `boardwatch init` first")
        raise typer.Exit(code=1)

    nights_n = settings.full_sweep_nights
    providers = sorted(HEAD_SCAN_PROVIDERS)
    with engine.connect() as conn:
        armed_run = first_scoped_run(conn, providers)
        armed = {p: run_started_at(conn, run).date() for p, run in armed_run.items()}
        today = utcnow().date()
        earliest = min([*armed.values(), today])
        since = earliest - timedelta(days=WEEK_NIGHTS * (BASELINE_WEEKS + 1))
        since_at = datetime.combine(since, datetime.min.time())
        rows = provider_runs(conn, providers, since_at)
        fleet_runs = nightly_runs(conn, since_at)
        boards = watched_boards(conn, providers)
        listings = latest_complete_listings(
            conn, [cid for ids in boards.values() for cid in ids], None
        )
    # The fleet and the one anchor for every provider and the dead slots: every nightly, whatever
    # providers it scanned, not only the head-scan providers' rows.
    fleet = funnel_nights([
        funnel_run(run_id, at, _artifact(out_root, run_id)) for run_id, at in fleet_runs
    ])
    latest = max((at.date() for _, at in fleet_runs), default=None)
    reports = []
    for provider in providers:
        costs = [
            (cid, int(listings[cid].listing_pages or 1) if cid in listings else 1)
            for cid in boards[provider]
        ]
        nights = nights_of([r for r in rows if r.provider == provider])
        reports.append(
            ProviderArming(
                provider=provider,
                configured=provider in settings.head_scan_providers,
                stagger=stagger(costs, nights_n),
                closures=closure_check(nights, armed.get(provider), latest),
                dead=dead_check(fleet, armed.get(provider), latest),
                nights=tuple(nights),
            )
        )

    if as_json:
        typer.echo(json.dumps({
            "providers": [to_dict(r) for r in reports],
            "fleet": [funnel_night_dict(n) for n in fleet],
        }, indent=2))
        return
    for report in reports:
        _print(report)
    typer.echo(f"fleet, from each nightly's funnel artifact under {out_root}:")
    typer.echo("  night       runs funnels  scan_s  liveness_checked  liveness_dead")
    for night in fleet[-SHOWN_NIGHTS:]:
        typer.echo(f"  {_fleet_line(night)}")


def _artifact(out_root: Path, run_id: int) -> dict[str, object] | None:
    """The run's funnel artifact, or None when it is absent or not a JSON object (the night's
    `funnels` count then says it was not read)."""
    path = resolve_run_artifact(out_root, run_id)
    if path is None:
        return None
    try:
        artifact = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return artifact if isinstance(artifact, dict) else None


def _print(report: ProviderArming) -> None:
    closures = report.closures
    armed = "not armed" if closures.armed is None else f"armed {closures.armed.isoformat()}"
    configured = "in" if report.configured else "not in"
    typer.echo(f"{report.provider}: {armed} ({configured} head_scan_providers)")
    typer.echo(f"  stagger: {_stagger_line(report.stagger)}")
    for line in _closure_lines(closures):
        typer.echo(f"  {line}")
    typer.echo(f"  {_dead_line(report.dead, closures.armed is not None)}")
    typer.echo(
        "  night       runs boards full window head failed   pages requests  req_s   new closed"
        " reopen (full)"
    )
    for night in report.nights[-SHOWN_NIGHTS:]:
        typer.echo(f"  {_night_line(night)}")
    typer.echo("")


def _fleet_line(n: FunnelNight) -> str:
    def opt(v: int | float | None, fmt: str) -> str:
        return "—" if v is None else format(v, fmt)

    # A night some of whose runs carried no liveness reading prints none: a part is not the night.
    partial = n.liveness_runs < len(n.runs) and n.liveness_dead is not None
    checked = "partial" if partial else opt(n.liveness_checked, ",d")
    dead = "partial" if partial else opt(n.liveness_dead, ",d")
    return (
        f"{n.night.isoformat()} {len(n.runs):>4} {n.artifacts:>7} "
        f"{opt(n.scan_seconds, ',.0f'):>7} {checked:>17} {dead:>14}"
    )


def _stagger_line(s: Stagger) -> str:
    if not s.boards:
        return "no watched boards"
    per_night = " · ".join(f"{p:,}" for p in s.night_pages)
    heaviest = "—" if s.heaviest is None else f"{s.heaviest:.2f}×"
    return (
        f"{s.boards:,} boards, {s.pages:,} pages over {s.nights} nights: {per_night}; heaviest "
        f"night {heaviest} an even share (largest board {s.largest_board:,} pages)"
    )


def _closure_lines(c: ClosureCheck) -> list[str]:
    weeks = " · ".join(f"{w.closed:,} ({w.nights} nights)" for w in c.baseline) or "no nights"
    spread = "—" if c.baseline_spread is None else f"{c.baseline_spread:.0%}"
    lines = [
        f"closures per {WEEK_NIGHTS}-night week before "
        f"{'arming' if c.armed else 'tonight'}, oldest first: {weeks}; "
        f"largest week-to-week change {spread}"
    ]
    if c.armed is None:
        return lines
    if c.armed_week is None:
        lines.append(f"armed week: waiting for its {WEEK_NIGHTS} nights")
        return lines
    change = "—" if c.change is None else f"{c.change:+.0%}"
    within = {None: "not measurable", True: "yes", False: "NO"}[c.within_spread]
    lines.append(
        f"armed week: {c.armed_week.closed:,} closures ({c.armed_week.nights} nights), {change} "
        f"against the week before; within the baseline's own change: {within}"
    )
    return lines


def _dead_line(d: DeadCheck, armed: bool) -> str:
    weeks = " · ".join(f"{w.dead:,} ({w.nights} nights)" for w in d.baseline) or "no readings"
    line = (
        f"liveness dead per {WEEK_NIGHTS}-night week, fleet, before "
        f"{'arming' if armed else 'tonight'}: {weeks}"
    )
    if d.armed_week is not None:
        change = "—" if d.change is None else f"{d.change:+.0%}"
        line += f"; armed week {d.armed_week.dead:,} ({d.armed_week.nights} nights), {change}"
    return line


def _night_line(n: Night) -> str:
    def opt(v: int | float | None, fmt: str) -> str:
        return "—" if v is None else format(v, fmt)

    return (
        f"{n.night.isoformat()} {len(n.runs):>4} {n.boards:>6,} {n.full:>4,} {n.window:>6,} "
        f"{n.head:>4,} {n.failed:>6,} {opt(n.listing_pages, ',d'):>7} "
        f"{opt(n.fetch_requests, ',d'):>8} {opt(n.request_seconds, ',.0f'):>6} "
        f"{n.new:>5,} {n.closed:>6,} {n.reopened:>6,} {n.reopened_full:>6,}"
    )
