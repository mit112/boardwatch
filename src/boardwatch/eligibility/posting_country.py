"""Give a posting a new version when a verdict rests on countries its location no longer names.

A work-authorization decision can depend on the country the posting is in (D-755), and every such
decision records the countries it read (`eligibility.resolve.POSTING_LOCATION`). A location change
makes no posting version by itself, and neither does an edit to the location tables, so without
this the old verdict would stand. The new version carries the same body and the same hash: every
reader takes a posting's newest version, so the posting is evaluated again, the judge reads it
again, and no reader has to know why.

The capture reason is `backfill_original`, because the JD did not change: `revised` is the one
reason the JD-change reads count (`store.queries.REVISION_CAPTURE_REASON`).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Connection, and_, func, insert, literal, select, tuple_
from sqlalchemy.sql.elements import ColumnElement

from boardwatch.eligibility.engine import ENGINE_KIND, engine_version
from boardwatch.eligibility.resolve import POSTING_LOCATION, recorded_countries
from boardwatch.rank.location_data import AUTHORIZATION_PACKS
from boardwatch.rank.location_gate import resolve_countries
from boardwatch.store.queries import first_seen_since_clause
from boardwatch.store.tables import (
    eligibility_evaluations,
    eligibility_inputs,
    eligibility_requirements,
    eligibility_support,
    posting_versions,
    postings,
    quarantined_bodies,
)


def countries_of(locations: object) -> frozenset[str]:
    """The ISO-3 countries a stored `postings.locations_json` names; empty when none can be read."""
    if not isinstance(locations, (list, tuple)):
        return frozenset()
    return resolve_countries(
        [item for item in locations if isinstance(item, str)], AUTHORIZATION_PACKS,
        disambiguate_subdivisions=True,
    )


def current_open_version(first_seen_since: datetime | None) -> ColumnElement[bool]:
    """The reversion and pending scans must agree on which versions can be evaluated.

    In particular, copying a held version would give it a new id outside quarantine.
    """
    newest = posting_versions.alias("pv_newer")
    newer = (
        select(newest.c.id)
        .where(
            newest.c.posting_id == posting_versions.c.posting_id,
            tuple_(newest.c.captured_at, newest.c.id)
            > tuple_(posting_versions.c.captured_at, posting_versions.c.id),
        )
        .exists()
    )
    quarantined = (
        select(quarantined_bodies.c.posting_version_id)
        .where(
            quarantined_bodies.c.posting_version_id == posting_versions.c.id,
            quarantined_bodies.c.reopened_at.is_(None),
        )
        .exists()
    )
    current = and_(postings.c.status == "open", ~newer, ~quarantined)
    if first_seen_since is not None:
        return and_(current, first_seen_since_clause(first_seen_since))
    return current


def reversion_moved_postings(
    conn: Connection, *, profile_hash: str, rules_hash: str, now: datetime,
    first_seen_since: datetime | None,
) -> int:
    """Append a version for each open posting whose current verdict read other countries."""
    rows = conn.execute(
        select(
            posting_versions.c.id,
            posting_versions.c.posting_id,
            postings.c.locations_json,
            eligibility_support.c.evidence_quote,
        )
        .distinct()
        .select_from(eligibility_support)
        .join(
            eligibility_requirements,
            eligibility_requirements.c.id == eligibility_support.c.requirement_id,
        )
        .join(
            eligibility_evaluations,
            eligibility_evaluations.c.id == eligibility_requirements.c.evaluation_id,
        )
        .join(eligibility_inputs, eligibility_inputs.c.id == eligibility_evaluations.c.input_id)
        .join(posting_versions, posting_versions.c.id == eligibility_inputs.c.posting_version_id)
        .join(postings, postings.c.id == posting_versions.c.posting_id)
        .where(
            eligibility_support.c.support_kind == POSTING_LOCATION,
            eligibility_inputs.c.profile_hash == profile_hash,
            eligibility_inputs.c.rules_hash == rules_hash,
            eligibility_evaluations.c.engine_kind == ENGINE_KIND,
            eligibility_evaluations.c.engine_version == engine_version(),
            current_open_version(first_seen_since),
        )
    ).all()
    moved = sorted(
        {
            int(row.id)
            for row in rows
            if recorded_countries(countries_of(row.locations_json)) != row.evidence_quote
        }
    )
    for version_id in moved:
        conn.execute(
            insert(posting_versions).from_select(
                ["posting_id", "content_hash", "body_text", "captured_at", "capture_reason"],
                select(
                    posting_versions.c.posting_id,
                    posting_versions.c.content_hash,
                    posting_versions.c.body_text,
                    # One instant for the pass; the id breaks a tie with the version it follows.
                    func.max(posting_versions.c.captured_at, literal(now)),
                    literal("backfill_original"),
                ).where(posting_versions.c.id == version_id),
            )
        )
    return len(moved)
