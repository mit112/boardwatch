"""boardwatch gaps — the requirement terms your delivered leads ask for and your résumé lacks
(T383, D-732). Reads `delivery/api.gaps_payload`, the same function the web panel reads.

Read-only: it opens the store through `get_readonly_engine` after `require_current_schema`, so it
never creates, migrates or changes a store, and an absent or older one is refused.
"""

from __future__ import annotations

import sys
from enum import StrEnum

import typer
from rich.console import Console

from boardwatch.cli._json_out import emit_json, narrative
from boardwatch.cli._unreadable_store import refuse_unreadable_store
from boardwatch.core.settings import load_settings
from boardwatch.delivery.api import ApiContext, gaps_payload
from boardwatch.store.db import (
    StoreNeedsMigrationError,
    get_readonly_engine,
    require_current_schema,
    schema_chain,
)

console = Console()


class Lane(StrEnum):
    APPLY = "apply"
    REVIEW = "review"
    ALL = "all"


_PROBLEMS = {
    "no_resume": "no readable master résumé — run `boardwatch tailor init`, then `tailor validate`",
    "no_taxonomy": "the skills taxonomy could not be loaded — check your taxonomy override",
}


def gaps(
    ctx: typer.Context,
    days: int = typer.Option(30, "--days", min=1, help="Leads delivered in the last N days."),
    lane: Lane = typer.Option(  # noqa: B008
        Lane.ALL, "--lane",
        help="Which lane's leads to count; closed leads count only under `all`.",
    ),
    min_share: float = typer.Option(
        0.1, "--min-share", min=0.0, max=1.0,
        help="List only terms asked for by at least this share of the leads.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON instead of text."),
) -> None:
    """Requirement terms your delivered leads ask for that your master résumé does not claim as
    a skill, with the share of your delivered leads that ask for each."""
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
    except StoreNeedsMigrationError as exc:
        out.print(str(exc))
        raise typer.Exit(code=1) from None
    api_ctx = ApiContext(
        settings=settings, out_root=settings.data_dir, queue_root=settings.data_dir,
        owner_name="", platform=sys.platform,
    )
    try:
        with engine.connect() as conn:
            payload = gaps_payload(conn, api_ctx, days=days, lane=lane.value)
    finally:
        engine.dispose()
    if payload["problem"] is not None:
        out.print(_PROBLEMS[payload["problem"]])
        raise typer.Exit(code=1)
    payload["min_share"] = min_share
    payload["terms"] = [t for t in payload["terms"] if t["share"] >= min_share]
    if as_json:
        emit_json(payload)
        return
    _print(payload)


def _print(payload: dict[str, object]) -> None:
    lanes = payload["lanes"]
    assert isinstance(lanes, dict)
    console.print(
        f"{payload['leads']} leads delivered in the last {payload['window_days']} days "
        f"(lane: {payload['lane']}; apply {lanes['apply']}, review {lanes['review']}, "
        f"closed {lanes['closed']}), ineligible ones left out."
    )
    console.print(
        f"{payload['measured']} named a recognized requirement term; "
        f"{payload['no_requirements']} named none; {payload['unmeasured']} could not be read."
    )
    console.print(
        f"Your résumé already claims {payload['have_terms']} of the terms they ask for."
    )
    terms = payload["terms"]
    assert isinstance(terms, list)
    if not terms:
        console.print(f"No term reaches a share of {payload['min_share']:.0%}.")
        return
    console.print("Share = share of your delivered leads that ask for it.")
    for bucket, heading in (
        ("gap", "Not on your résumé"),
        ("mentioned", "On your résumé, but not as a skill — write it down as one"),
    ):
        rows = [t for t in terms if t["bucket"] == bucket]
        if not rows:
            continue
        console.print(f"\n{heading}:")
        for t in rows:
            examples = ", ".join(f"#{pid}" for pid in t["examples"])
            console.print(
                f"  {t['term']:<24} {t['share']:>4.0%}  {t['leads']:>4} leads  "
                f"{'/'.join(t['lanes']):<18} e.g. {examples}"
            )
