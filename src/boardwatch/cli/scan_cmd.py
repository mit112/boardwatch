"""boardwatch scan (§2.3). P0 reports board/posting counts; the filter-match
count is added by Task 14, which owns the filter code."""

from __future__ import annotations

import typer
from rich.console import Console

from boardwatch.cli._hints import print_next_step
from boardwatch.cli.context import build_context
from boardwatch.scan.coordinator import ScanLockHeldError, run_scan

console = Console()


def scan(
    ctx: typer.Context,
    company: str | None = typer.Option(None, "--company", help="Scan only this company slug."),
    provider: list[str] | None = typer.Option(  # noqa: B008
        None, "--provider", help="Scan only these providers. Repeat for more than one."
    ),
) -> None:
    """Fetch every watched board and record new, changed and closed postings."""
    app_ctx = build_context(ctx.obj, ensure=False)  # run_scan migrates inside the lock
    try:
        summary = run_scan(app_ctx.engine, app_ctx.settings, company=company, provider=provider)
    except ScanLockHeldError as exc:
        console.print(str(exc))  # names the blocking pid when the sidecar has one (D-043)
        raise typer.Exit(code=2) from None
    from boardwatch.cli.top_cmd import count_filter_matches

    line = (
        f"Scanned {summary.companies} companies · {summary.providers} provider(s) · "
        f"complete {summary.complete} · partial {summary.partial} · failed {summary.failed} · "
        f"unchanged {summary.unchanged} · "
        # T340: named only when a head scan ran, so the line reads as before until one is armed
        f"{f'head {summary.head} · ' if summary.head else ''}{summary.open_postings} open postings"
    )
    if summary.empty_complete_guarded:
        # Named, not counted: an operator seeing this needs to know WHICH board answered empty,
        # because the two causes — a degraded provider and a renamed slug — are told apart by
        # looking at that board.
        line += (
            f" · {len(summary.empty_complete_guarded)} empty-complete guarded "
            f"({', '.join(sorted(summary.empty_complete_guarded))})"
        )
    matches = count_filter_matches(app_ctx.engine, app_ctx.settings)
    if matches is not None:
        # "ranking filters", not "your filters": this count comes from the ranker and would
        # contradict `top` once `top` hides postings persisted as ineligible.
        line += f" · {matches} match ranking filters"
    console.print(line)
    print_next_step(console, "run `boardwatch top` to see your ranked shortlist")
