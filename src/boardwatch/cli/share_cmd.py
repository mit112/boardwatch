"""boardwatch share-result — draft an outcome card and open it as a prefilled GitHub Discussion
(T395, D-748). The logic is `reports/share_result.py`.

It reads the store through `get_readonly_engine` after `require_current_schema`, so it never
creates, migrates or changes a store. It writes one file, the answers in `share-result.json` in
the data dir. It makes no network call and never posts: the browser opens a draft the person
submits from their own account.
"""

from __future__ import annotations

import json
import webbrowser
from datetime import timedelta

import typer
from rich.console import Console
from rich.markup import escape

from boardwatch.cli._unreadable_store import refuse_unreadable_store
from boardwatch.core.clock import utcnow
from boardwatch.core.settings import load_settings
from boardwatch.rank.role_taxonomy import declared_field, load_role_taxonomy
from boardwatch.reports.outcomes import load_records
from boardwatch.reports.share_result import (
    ANSWERS,
    LATER_DAYS,
    LEVELS,
    STATE_FILE,
    StateFileError,
    decide,
    discussion_url,
    draft_card,
    load_state,
    record_answer,
    render,
    save_state,
)
from boardwatch.store.db import (
    StoreNeedsMigrationError,
    get_readonly_engine,
    require_current_schema,
    schema_chain,
)

console = Console()


def _choose(prompt: str, choices: list[str], default: str) -> str:
    """Ask until the answer is one of `choices`; an empty answer is `default`."""
    while True:
        answer = str(typer.prompt(prompt, default=default)).strip().lower()
        if answer in choices:
            return answer
        console.print(f"Answer one of: {', '.join(choices)}.")


def share_result(ctx: typer.Context) -> None:
    """Draft an anonymous outcome card from your own applications and open it as a prefilled
    "User results" discussion for you to post. boardwatch itself posts nothing."""
    settings = load_settings(data_dir=ctx.obj)
    try:
        with refuse_unreadable_store(console.print):
            require_current_schema(
                settings.data_dir, schema_chain(), busy_timeout_ms=settings.busy_timeout_ms
            )
        engine = get_readonly_engine(settings.data_dir, busy_timeout_ms=settings.busy_timeout_ms)
    except FileNotFoundError:
        console.print("schema: ABSENT — run `boardwatch init` first")
        raise typer.Exit(code=1) from None
    except StoreNeedsMigrationError as exc:
        console.print(str(exc))
        raise typer.Exit(code=1) from None
    try:
        with engine.connect() as conn:
            records = load_records(conn)
    finally:
        engine.dispose()
    now = utcnow()
    counts = draft_card(records, now, field=None, level="1")
    if counts is None:
        console.print("Nothing to share yet: no application is marked applied.")
        return
    milestone = counts["milestone"]
    state_path = settings.data_dir / STATE_FILE
    try:
        state = load_state(state_path)
    except StateFileError:
        console.print(
            f"{escape(str(state_path))} is not a file share-result can read, so it cannot tell "
            "whether you answered never. Delete it to be asked again."
        )
        raise typer.Exit(code=1) from None
    why_not = decide(state, milestone, now)
    if why_not == "never":
        console.print(
            f"You answered never, so boardwatch will not ask again. The answer is in "
            f"{escape(str(state_path))}; delete that file to be asked again."
        )
        return
    if why_not == "asked":
        console.print(f"Already asked about the `{milestone}` milestone; the next one asks again.")
        return
    if why_not == "later":
        again = state["milestones"][milestone]["at"][:10]
        console.print(
            f"You asked to be reminded later; this asks again {LATER_DAYS} days after {again}."
        )
        return

    console.print(f"Your ledger reached the `{milestone}` milestone. How much should the card say?")
    for key, label in LEVELS.items():
        console.print(f"  {key}: {label}")
    level = _choose("Level", list(LEVELS), "1")
    field = declared_field(load_role_taxonomy(settings.config_dir)) if level == "2" else None
    card = draft_card(records, now, field=field, level=level)
    assert card is not None
    title, body = render(card)
    url = discussion_url(title, body)
    console.print("The exact payload (the card, then the discussion it drafts):")
    console.print(escape(json.dumps(card, indent=2, ensure_ascii=False)), highlight=False)
    console.print(f"Title: {escape(title)}", highlight=False)
    console.print(escape(body), highlight=False)
    console.print(f"URL: {escape(url)}", highlight=False, soft_wrap=True)
    answer = _choose(
        "Open it in your browser to post from your own account? yes / later / never",
        list(ANSWERS), "later",
    )
    save_state(state_path, record_answer(state, milestone, answer, now))
    if answer == "yes":
        if webbrowser.open(url):
            console.print("Opened. Edit it and submit it yourself; boardwatch posts nothing.")
        else:
            console.print(
                "No browser could be opened here: copy the URL above into one. Edit it and "
                "submit it yourself; boardwatch posts nothing."
            )
    elif answer == "later":
        console.print(f"Asking again after {(now + timedelta(days=LATER_DAYS)).date()}, once.")
    else:
        console.print("boardwatch will not ask again.")
