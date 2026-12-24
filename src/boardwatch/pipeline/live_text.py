"""T453: put the job text on the page the liveness probe just read to the eligibility rules.

A posting under an unwatched company is read once, by the lane that found it, and an employer who
edits the ad later is not seen. Measured 2026-12-22: 41 of one night's 100 slate leads carried text
30 or more days old, and of 55 lane leads whose live page could be read the rules rejected 11 on the
live text that they had passed on the stored one. A watched board is left out: its scan is the
record of truth for the text, and 0 of 19 were rejected.

The probe has already downloaded the page, so this asks nobody anything.

**Only a rejection is acted on.** The live text becomes the posting's current version and the lead
is withheld from this run; the next eligibility pass writes the verdict, with its quoted span,
against that version. Any other difference is dropped: a stored revision discards the judge's
reading and can send a built lead to review (`revised_since_build`), and most differences are
formatting.

A lane that lists the posting again may put its older copy back. The lead is then read here again
before it can be delivered.
"""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy import Engine, select

from boardwatch.core.models import CONVERGED_SECONDHAND, RawPosting
from boardwatch.core.normalize import content_hash
from boardwatch.core.settings import Settings
from boardwatch.eligibility.catalog import load_rules
from boardwatch.eligibility.engine import evaluate
from boardwatch.eligibility.facts import parse_policy
from boardwatch.eligibility.preflight import engine_facts
from boardwatch.lanes.quality import assess_body, is_employer_body
from boardwatch.rank.location_gate import resolve_countries
from boardwatch.scan.apply import apply_refetched
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.queries import get_profile
from boardwatch.store.tables import companies, postings


def reject_by_live_text(
    engine: Engine, settings: Settings, ads: Mapping[int, str]
) -> tuple[set[int], list[str]]:
    """Store the live text of each unwatched posting the rules reject on it; return those ids and
    one line per posting that could not be read or stored.

    `ads` is posting id -> the ad's HTML (`Liveness.ad_html`). Text that fails the lanes' own body
    check, that the quarantine would withhold as an aggregator's page (no verdict would ever follow
    it), or that is the text already stored, is ignored.

    One posting's fault is its own: each store is its own commit, so a rejection already stored has
    to reach the caller whatever happens to the next posting."""
    if not ads:
        return set(), []
    with engine.connect() as conn:
        profile = get_profile(conn)
        rows = [
            row
            for chunk in id_chunks(sorted(ads))
            for row in conn.execute(
                select(
                    postings.c.id, postings.c.company_id, postings.c.provider_posting_id,
                    postings.c.title, postings.c.url, postings.c.locations_json,
                    postings.c.content_hash,
                )
                .join(companies, companies.c.id == postings.c.company_id)
                .where(
                    postings.c.id.in_(chunk),
                    postings.c.status == "open",
                    companies.c.watched.is_(False),
                )
            )
        ]
    if profile is None:
        return set(), []
    facts = engine_facts(profile.eligibility_facts_json, settings.config_dir)
    policy = parse_policy(profile.eligibility_policy_json)
    catalog = load_rules(settings.config_dir)
    rejected: set[int] = set()
    errors: list[str] = []
    for row in rows:
        posting_id = int(row.id)
        try:
            text, unreadable = assess_body(ads[posting_id], title=str(row.title))
            if (
                unreadable is not None
                or not is_employer_body(text)
                or content_hash(text) == row.content_hash
            ):
                continue
            locations = list(row.locations_json or [])
            result = evaluate(text, facts, policy, catalog, resolve_countries(locations))
            if result.verdict != "ineligible":
                continue
            url = str(row.url or "")
            apply_refetched(
                engine,
                RawPosting(
                    provider_posting_id=str(row.provider_posting_id),
                    title=str(row.title),
                    url=url,
                    locations=locations,
                    body_text=text,
                    raw_json={},
                    # The page is read for its text alone; every other column stays the lane's.
                    secondhand=CONVERGED_SECONDHAND - {"body_text"},
                ),
                int(row.company_id),
                url,
            )
        except Exception as exc:  # noqa: BLE001 - see the docstring
            errors.append(f"live text: posting {posting_id} not read ({type(exc).__name__}: {exc})")
            continue
        rejected.add(posting_id)
    return rejected, errors


__all__ = ["reject_by_live_text"]
