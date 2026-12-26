"""boardwatch scan (§2.3). P0 reports board/posting counts; the filter-match
count is added by Task 14, which owns the filter code."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import typer
from rich.console import Console

from boardwatch.cli._hints import print_next_step
from boardwatch.cli.context import build_context
from boardwatch.rank.job_tiers import CONFIG_FILENAME, load_employer_lists, read_employer
from boardwatch.rank.sponsors import load_sponsor_index
from boardwatch.scan.coordinator import ScanLockHeldError, run_scan

console = Console()


def _top_employer(config_dir: Path) -> Callable[[str], bool]:
    """Whether a company is a top employer, by the tiers' own rule (D-826). A list that cannot be
    read is refused: scanning by the filings alone would drop employers without a word. The
    filings are optional, as they are for the tiers, and their absence is said."""
    lists = load_employer_lists(config_dir)
    if lists.problem is not None:
        console.print(lists.problem, markup=False)
        raise typer.Exit(code=2)
    index = load_sponsor_index(config_dir)
    if index.problem is not None:
        console.print(f"only your own list counts: {index.problem}", markup=False)
    return lambda name: read_employer(name, index, lists).top


def scan(
    ctx: typer.Context,
    company: str | None = typer.Option(None, "--company", help="Scan only this company slug."),
    provider: list[str] | None = typer.Option(  # noqa: B008
        None, "--provider", help="Scan only these providers. Repeat for more than one."
    ),
    top_employers: bool = typer.Option(
        False,
        "--top-employers",
        help="Scan only the boards of top employers: 100+ visa filings, or on your job-tiers.toml.",
    ),
) -> None:
    """Fetch every watched board and record new, changed and closed postings."""
    if top_employers and (company is not None or provider):
        console.print("--top-employers cannot be combined with --company or --provider")
        raise typer.Exit(code=2)
    app_ctx = build_context(ctx.obj, ensure=False)  # run_scan migrates inside the lock
    employer = _top_employer(app_ctx.settings.config_dir) if top_employers else None
    try:
        summary = run_scan(
            app_ctx.engine, app_ctx.settings, company=company, provider=provider, employer=employer
        )
    except ScanLockHeldError as exc:
        console.print(str(exc))  # names the blocking pid when the sidecar has one (D-043)
        raise typer.Exit(code=2) from None
    if top_employers and summary.companies == 0:
        console.print(
            f"no watched board belongs to a top employer; list yours in {CONFIG_FILENAME}"
        )
        raise typer.Exit(code=1)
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
