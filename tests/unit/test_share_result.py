"""T395: `reports/share_result.py`, the outcome card and when it asks.

The ledgers are synthetic and built here; every expected count is counted by hand from the
fixture. Each test that defends a rule names the mutation it was watched failing against.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

from boardwatch.reports import share_result as sr
from boardwatch.reports.outcomes import Event, Record

NOW = datetime(2026, 12, 6, 18, 0)
FIRST_SEEN = "2026-10-01T09:00:00"
POSTED = "2026-09-30T00:00:00"

#: What a card may never carry, as a key or inside a key's name.
DENY = ("employer", "company", "title", "name", "date", "_at", "first_seen", "posted", "url",
        "folder", "pdf", "why", "persona", "provider")


def _record(
    rid: int, age_days: float, path: tuple[str, ...] = (), *, source: str = "user",
    tailored: bool = False, judged: bool = False,
) -> Record:
    submitted = NOW - timedelta(days=age_days)
    events = [Event("applied", submitted, submitted, event_type="created", source=source)]
    for i, status in enumerate(path, start=1):
        at = submitted + timedelta(days=i)
        events.append(Event(status, at, at, source=source))
    sent: dict[str, Any] = {
        "artifact_id": 7 if tailored else None, "judge_verdict": "eligible" if judged else None,
        "provider": "greenhouse", "first_seen": FIRST_SEEN, "posted_at": POSTED, "score": 0.7,
        "persona": "backend", "queue_folder": "applied/Acme Robotics - Staff Engineer",
    }
    return Record(rid, path[-1] if path else "applied", submitted, tuple(events), sent)


#: By hand: 4 applications; #2 is 5 days old with no answer (awaiting); #3 was interviewed and
#: then rejected; #4 got an offer. Responses 2 (#3, #4), interviews 2, offers 1.
LEDGER = (
    _record(1, 40),
    _record(2, 5),
    _record(3, 30, ("interviewing", "rejected"), tailored=True),
    _record(4, 30, ("interviewing", "offer"), source="web", judged=True),
)


def test_the_counts_are_the_ledgers() -> None:
    card = sr.draft_card(LEDGER, NOW, field=None, level="1")
    assert card == {
        "milestone": "offer", "applications": 4, "awaiting_answer": 1, "responses": 2,
        "interviews": 2, "offers": 1,
    }


def test_the_milestone_is_the_furthest_tier_reached() -> None:
    """Mutation watched failing: the milestone read from the newest application's status."""
    assert sr.draft_card((_record(1, 3),), NOW, field=None, level="1")["milestone"] == "applied"  # type: ignore[index]
    responded = (_record(1, 30, ("rejected",)), _record(2, 3))
    assert sr.draft_card(responded, NOW, field=None, level="1")["milestone"] == "responded"  # type: ignore[index]
    interviewed = (_record(1, 30, ("interviewing", "rejected")), _record(2, 3))
    assert sr.draft_card(interviewed, NOW, field=None, level="1")["milestone"] == "interviewed"  # type: ignore[index]


def test_an_empty_ledger_has_no_card() -> None:
    assert sr.draft_card((), NOW, field=None, level="2") is None


def test_the_default_level_is_counts_only() -> None:
    """Mutation watched failing: `field` added at every level."""
    card = sr.draft_card(LEDGER, NOW, field="software", level="1")
    assert card is not None
    assert tuple(card) == sr.COUNT_KEYS
    assert "software" not in "".join(sr.render(card))


def test_the_context_level_adds_field_and_features_read_from_the_ledger() -> None:
    card = sr.draft_card(LEDGER, NOW, field="software", level="2")
    assert card is not None
    assert tuple(card) == sr.COUNT_KEYS + sr.CONTEXT_KEYS
    assert card["field"] == "software"
    assert card["features"] == ["tailored résumé", "final-gate judge", "review page"]
    plain = sr.draft_card((_record(1, 40),), NOW, field=None, level="2")
    assert plain is not None
    assert (plain["field"], plain["features"]) == ("not declared", [])


def test_no_card_holds_an_employer_title_name_or_date() -> None:
    """The deny-list, on the card's keys and on every string it renders into. Mutation watched
    failing: `card["company"] = ...` added to `draft_card` (the key check), and the snapshot's
    `queue_folder` copied into the body (the text check)."""
    for level in sr.LEVELS:
        card = sr.draft_card(LEDGER, NOW, field="software", level=level)
        assert card is not None
        for key in card:
            assert not any(word in key for word in DENY), key
        title, body = sr.render(card)
        url = sr.discussion_url(title, body)
        for text in (title, body, url):
            assert "Acme" not in text and "Staff Engineer" not in text
            assert "greenhouse" not in text and "backend" not in text
            assert not re.search(r"\d{4}-\d{2}-\d{2}", text), text


def test_the_url_drafts_a_user_results_discussion_in_the_declared_repository() -> None:
    card = sr.draft_card(LEDGER, NOW, field=None, level="1")
    assert card is not None
    title, body = sr.render(card)
    parts = urlsplit(sr.discussion_url(title, body))
    assert (parts.scheme, parts.netloc, parts.path) == (
        "https", "github.com", "/mit112/boardwatch/discussions/new"
    )
    query = parse_qs(parts.query)
    assert query == {"category": ["user-results"], "title": [title], "body": [body]}
    assert title == "4 applications, 2 interviews, 1 offers"


# ------------------------------------------------------------------------------ when it asks


def _answered(answer: str, milestone: str = "applied", at: datetime = NOW) -> dict[str, Any]:
    return sr.record_answer({"never": False, "milestones": {}}, milestone, answer, at)


def test_a_first_milestone_is_asked() -> None:
    assert sr.decide({"never": False, "milestones": {}}, "applied", NOW) is None


def test_yes_is_not_asked_again_for_that_milestone_but_the_next_one_is() -> None:
    state = _answered("yes")
    assert sr.decide(state, "applied", NOW + timedelta(days=400)) == "asked"
    assert sr.decide(state, "responded", NOW) is None


def test_never_is_permanent_and_covers_every_milestone() -> None:
    """Mutation watched failing: `never` recorded on its milestone only."""
    state = _answered("never")
    for milestone in sr.MILESTONES:
        assert sr.decide(state, milestone, NOW + timedelta(days=4000)) == "never"


def test_later_asks_again_once_after_thirty_days() -> None:
    """Mutation watched failing: the second `later` reset the count, asking every 30 days."""
    state = _answered("later")
    assert sr.decide(state, "applied", NOW + timedelta(days=29)) == "later"
    again = NOW + timedelta(days=30)
    assert sr.decide(state, "applied", again) is None
    state = sr.record_answer(state, "applied", "later", again)
    assert sr.decide(state, "applied", again + timedelta(days=400)) == "asked"
