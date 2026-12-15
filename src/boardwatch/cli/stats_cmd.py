"""boardwatch stats: a one-screen read-only readout over the local DB.

Supersedes the scattered ad-hoc counts (`scan`'s "N match ranking filters",
`eligibility summary`'s evaluated/verdict counts, `top`'s "N hidden as ineligible") as the
single aggregation surface. Read-only; keyless; no network.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from boardwatch.cli._json_out import emit_json, narrative
from boardwatch.cli._profile_row import refuse_unusable_profile_row
from boardwatch.cli._unreadable_store import refuse_unreadable_store
from boardwatch.cli.context import build_context
from boardwatch.core.clock import utcnow
from boardwatch.core.settings import load_settings
from boardwatch.eligibility.catalog import CatalogError
from boardwatch.eligibility.facts import ProfileRowInvalid
from boardwatch.reports.fast_rejections import fast_rejections_payload
from boardwatch.reports.outcomes import count_withdrawn, load_records, outcomes_report
from boardwatch.reports.stats import compute_stats
from boardwatch.store.db import (
    StoreNeedsMigrationError,
    WalUnsafeFilesystemError,
    get_readonly_engine,
    require_current_schema,
    schema_chain,
)

console = Console()

#: `stats` alone is the readout below; `stats outcomes` is T398's report.
stats_app = typer.Typer(invoke_without_command=True)


@stats_app.callback(invoke_without_command=True)
def stats(
    ctx: typer.Context,
    days: int = typer.Option(7, "--days", help="Trailing window for qualified/week."),
    as_json: bool = typer.Option(
        False, "--json", help="Emit one JSON object instead of the tables."
    ),
) -> None:
    """Qualified-opportunities/week and the discovery pipeline, from your local DB."""
    if ctx.invoked_subcommand is not None:
        return
    out = narrative(as_json, console)
    app_ctx = build_context(ctx.obj)
    try:
        report = compute_stats(
            app_ctx.engine, app_ctx.settings, window_days=days, output_console=out
        )
    except ProfileRowInvalid as exc:
        refuse_unusable_profile_row(exc, out)
    if report is None:
        out.print("no profile yet — run `boardwatch init` first")
        raise typer.Exit(code=1)
    if as_json:
        emit_json(asdict(report))
        return
    qual = Table(title=f"Qualified opportunities (last {report.window_days}d)",
                 show_header=True, header_style="bold", title_justify="left")
    qual.add_column("Bucket")
    qual.add_column("Count", justify="right")
    qual.add_row("qualified", str(report.qualified))
    qual.add_row("uncertain", str(report.uncertain))
    qual.add_row("ineligible", str(report.ineligible))
    qual.add_row("unevaluated", str(report.unevaluated))
    console.print(qual)
    pipe = Table(title="Pipeline", show_header=True, header_style="bold", title_justify="left")
    pipe.add_column("Stage")
    pipe.add_column("Count", justify="right")
    pipe.add_row("seen (open)", str(report.seen))
    pipe.add_row("passes filters", str(report.passes_filters))
    pipe.add_row("  of which non-software (hidden from top)", str(report.non_swe))
    pipe.add_row("  of which zero signal (hidden from top)", str(report.zero_signal))
    pipe.add_row(
        "  of which over target band (hidden from top)", str(report.over_seniority)
    )
    pipe.add_row("not ineligible", str(report.not_ineligible))
    pipe.add_row("tracked (submitted)", str(report.tracked))
    console.print(pipe)


@stats_app.command("outcomes")
def outcomes(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Emit one JSON object."),
    fast: bool = typer.Option(
        False, "--fast-rejections",
        help="Instead: rejections within 48 h of submitting, with the rules that abstained on "
        "each posting (a possible unstated requirement, never a verdict).",
    ),
) -> None:
    """Whether your applications' responses follow boardwatch's score: response, interview
    and offer rates by score band and other segments, with their intervals."""
    settings = load_settings(data_dir=ctx.obj)
    out = narrative(as_json, console)
    try:
        with refuse_unreadable_store(out.print):
            require_current_schema(
                settings.data_dir, schema_chain(), busy_timeout_ms=settings.busy_timeout_ms
            )
        engine = get_readonly_engine(settings.data_dir, busy_timeout_ms=settings.busy_timeout_ms)
    except FileNotFoundError:
        out.print("schema: ABSENT — run `boardwatch init` first")
        raise typer.Exit(code=1) from None
    except (StoreNeedsMigrationError, WalUnsafeFilesystemError) as exc:
        out.print(str(exc))
        raise typer.Exit(code=1) from None
    try:
        with engine.connect() as conn:
            if fast:
                try:
                    report = fast_rejections_payload(conn, settings)
                except ProfileRowInvalid as exc:
                    refuse_unusable_profile_row(exc, out)
                except CatalogError as exc:
                    out.print(f"rules: {exc}")
                    raise typer.Exit(code=1) from None
            else:
                report = outcomes_report(
                    load_records(conn), utcnow(), withdrawn=count_withdrawn(conn)
                )
    finally:
        engine.dispose()
    if as_json:
        emit_json(report)
        return
    if fast:
        _print_fast_rejections(report)
        return
    _print_outcomes(report)


def _print_fast_rejections(report: dict[str, Any]) -> None:
    console.print(
        f"Fast rejections: {report['listed']} answered with a rejection within "
        f"{report['window_hours']} h of submitting. Each lists the rules that could not decide on "
        f"its posting: a {report['wording']}, never a verdict and never a rank change. You can "
        "add the missing profile fact; a catalog pattern goes through the corpus process."
    )
    if report["without_evaluation"]:
        console.print(
            f"{report['without_evaluation']} have no evaluation of the version sent, so nothing "
            "is known about their rules; they are left out of the counts below."
        )
    if report["historical_evaluation"]:
        console.print(
            f"{report['historical_evaluation']} of the {report['with_evaluation']} evaluations "
            "below are historical: made with an earlier profile or rules catalog."
        )
    for family in report["families"]:
        console.print(
            f"{escape(family['family'])} abstained on {family['rejections']} of "
            f"{report['with_evaluation']}"
        )
    for row in report["rows"]:
        where = (
            "posting not recorded" if row["posting_id"] is None
            else f"{row['company']} — {row['title']} (posting {row['posting_id']})"
        )
        console.print(
            f"application {row['application_id']}: {escape(where)}, rejected after "
            f"{row['hours_to_rejection']:.1f} h"
        )
        if row["evaluation"] is None:
            console.print("  no evaluation of the version sent")
        elif not row["abstains"]:
            console.print(f"  no rule abstained ({row['evaluation']} evaluation)")
        for a in row["abstains"]:
            fact = (
                f"missing fact {a['missing_fact']}" if a["missing_fact"]
                else f"reason {a['reason'] or 'not recorded'}"
            )
            console.print(
                f"  {escape(a['rule_id'])} ({a['requiredness']}): {escape(fact)}"
                f" {escape('[' + row['evaluation'] + ' evaluation]')}"
            )


def _said(r: dict[str, Any]) -> str:
    if r["n"] == 0:
        return "—"
    if r["rate"] is None:
        return f"{r['k']} of {r['n']}"
    lo, hi = r["ci"]
    # One decimal, as the web panel: two intervals that do not overlap must not print as touching.
    return f"{r['rate']:.1%} [{lo:.1%}–{hi:.1%}]"


def _print_outcomes(report: dict[str, Any]) -> None:
    rules = report["rules"]
    console.print(
        f"{report['applications']} applications: {report['resolved']} resolved, "
        f"{report['in_flight']} in flight (no answer yet, under {rules['no_response_after_days']} "
        f"days; in no rate), {report['no_snapshot']} with no record of what was sent (segment "
        f"`unknown`). {report['withdrawn_left_out']} withdrawn, left out."
    )
    console.print(report["headline"]["text"])
    overall = report["overall"]
    console.print(
        f"Overall: responded {_said(overall['responded'])}, interviewed "
        f"{_said(overall['interviewed'])}, offer {_said(overall['offer'])}."
    )
    d = report["days_to_answer"]
    median = "—" if d["median_days"] is None else f"{d['median_days']:.1f} days"
    console.print(
        f"Median days to an answer: {median} (n={d['n']}; {d['still_waiting']} still waiting, "
        f"excluded; {d['catch_up_excluded']} same-day catch-up entries excluded; "
        f"{d['timing_unknown']} with no submission time excluded)."
    )
    console.print(
        f"Rates need {rules['rate_floor']} resolved applications (below that, k of n); a "
        f"comparison needs {rules['compare_floor']} a side and intervals that do not overlap. "
        "Intervals are Wilson 95%."
    )
    for name, rows in report["segments"].items():
        table = Table(title=name.capitalize(), title_justify="left", header_style="bold")
        for column in ("segment", "resolved", "in flight", "responded", "interviewed", "offer"):
            table.add_column(column, justify="left" if column == "segment" else "right")
        for row in rows:
            table.add_row(
                escape(row["segment"]), str(row["resolved"]), str(row["in_flight"]),
                _said(row["responded"]), _said(row["interviewed"]), _said(row["offer"]),
            )
        console.print(table)
