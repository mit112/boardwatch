"""`boardwatch share-result`: draft an outcome card for the "User results" discussion (T395, D-748).

The card is drafted from the person's own ledger (`reports.outcomes.load_records`, the records
`stats outcomes` reads) and holds only the keys in `COUNT_KEYS` and `CONTEXT_KEYS`: counts, the
field their role taxonomy declares, and which boardwatch features their applications used. Never
an employer, a title, a name or a date. boardwatch posts nothing: the command shows the exact
payload and opens a prefilled GitHub Discussion URL for the person to submit from their own
account.

**When it asks.** Once per milestone the ledger reaches (`MILESTONES`, using T398's tiers).
"later" asks again at most once, `LATER_DAYS` days on. "never" is permanent and covers every
milestone. The answers live in `STATE_FILE` in the data dir.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from importlib.metadata import metadata
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from boardwatch.reports.outcomes import Record, fold

STATE_FILE = "share-result.json"
LATER_DAYS = 30
CATEGORY = "user-results"

#: The milestones a ledger can reach, least to most. One ask each.
MILESTONES: tuple[str, ...] = ("applied", "responded", "interviewed", "offer")

#: The "counts only" level, the default: the least exposed.
COUNT_KEYS: tuple[str, ...] = (
    "milestone", "applications", "awaiting_answer", "responses", "interviews", "offers",
)
#: Added at the "counts and context" level.
CONTEXT_KEYS: tuple[str, ...] = ("field", "features")

LEVELS: dict[str, str] = {"1": "counts only", "2": "counts, your field and the features you used"}
ANSWERS: tuple[str, ...] = ("yes", "later", "never")

#: The features a card can name, each read from the ledger itself: a closed catalog.
FEATURES: tuple[str, ...] = ("tailored résumé", "final-gate judge", "review page")


def _features(records: Sequence[Record]) -> list[str]:
    sents = [r.sent for r in records if r.sent is not None]
    used = {
        "tailored résumé": any(s.get("artifact_id") is not None for s in sents),
        "final-gate judge": any(s.get("judge_verdict") is not None for s in sents),
        "review page": any(e.source == "web" for r in records for e in r.events),
    }
    return [name for name in FEATURES if used[name]]


def draft_card(
    records: Sequence[Record], now: datetime, *, field: str | None, level: str
) -> dict[str, Any] | None:
    """The card at `level` (a key of `LEVELS`), or None when the ledger holds no application."""
    if not records:
        return None
    folds = [fold(r, now) for r in records]
    responses = sum(f.responded for f in folds)
    interviews = sum(f.interviewed for f in folds)
    offers = sum(f.offer for f in folds)
    reached = (True, responses > 0, interviews > 0, offers > 0)
    card: dict[str, Any] = {
        "milestone": [m for m, hit in zip(MILESTONES, reached, strict=True) if hit][-1],
        "applications": len(folds),
        "awaiting_answer": sum(not f.resolved for f in folds),
        "responses": responses,
        "interviews": interviews,
        "offers": offers,
    }
    if level == "2":
        card["field"] = field or "not declared"
        card["features"] = _features(records)
    return card


def render(card: Mapping[str, Any]) -> tuple[str, str]:
    """The discussion's title and body, written from the card's keys alone."""
    title = (
        f"{card['applications']} applications, {card['interviews']} interviews, "
        f"{card['offers']} offers"
    )
    lines = [
        "Drafted by `boardwatch share-result` from my own ledger; edit before posting.",
        "",
        f"- Applications: {card['applications']} ({card['awaiting_answer']} still awaiting an "
        "answer)",
        f"- Responses: {card['responses']}",
        f"- Interviews: {card['interviews']}",
        f"- Offers: {card['offers']}",
    ]
    if "field" in card:
        lines.append(f"- Field: {card['field']}")
        lines.append(f"- boardwatch features used: {', '.join(card['features']) or 'none'}")
    lines += ["", "What worked, what did not, and the caveats:", ""]
    return title, "\n".join(lines)


def repository_url() -> str:
    """The package's declared `Repository` URL (pyproject `[project.urls]`)."""
    for entry in metadata("boardwatch").get_all("Project-URL") or []:
        label, _, url = str(entry).partition(",")
        if label.strip() == "Repository":
            return url.strip()
    raise LookupError("the boardwatch package declares no Repository URL")


def discussion_url(title: str, body: str) -> str:
    query = urlencode({"category": CATEGORY, "title": title, "body": body})
    return f"{repository_url()}/discussions/new?{query}"


# ---------------------------------------------------------------------------- when it asks


class StateFileError(ValueError):
    """The answers file is not one this module wrote. Never reset silently: it may hold "never"."""


def load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"never": False, "milestones": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        valid = (
            isinstance(state, dict) and isinstance(state.get("never"), bool)
            and isinstance(state.get("milestones"), dict)
            and all(
                isinstance(e, dict) and e.get("answer") in ANSWERS
                and isinstance(e.get("asks"), int) and isinstance(e.get("at"), str)
                for e in state["milestones"].values()
            )
        )
    except (ValueError, UnicodeDecodeError):
        valid = False
    if not valid:
        raise StateFileError(path)
    result: dict[str, Any] = state
    return result


def save_state(path: Path, state: Mapping[str, Any]) -> None:
    """Replace the file whole through a sibling temp file, so a crash never leaves half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)


def decide(state: Mapping[str, Any], milestone: str, now: datetime) -> str | None:
    """None to ask now; otherwise why not."""
    if state.get("never"):
        return "never"
    entry = state.get("milestones", {}).get(milestone)
    if entry is None:
        return None
    if entry["answer"] == "yes":
        return "asked"
    if entry["asks"] >= 2:
        return "asked"
    if now - datetime.fromisoformat(entry["at"]) < timedelta(days=LATER_DAYS):
        return "later"
    return None


def record_answer(
    state: dict[str, Any], milestone: str, answer: str, now: datetime
) -> dict[str, Any]:
    if answer == "never":
        state["never"] = True
    milestones = state.setdefault("milestones", {})
    asks = milestones.get(milestone, {}).get("asks", 0) + 1
    milestones[milestone] = {"answer": answer, "at": now.isoformat(), "asks": asks}
    return state
