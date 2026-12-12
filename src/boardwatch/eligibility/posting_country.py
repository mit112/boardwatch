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

from sqlalchemy import Connection, insert, literal, select, tuple_

from boardwatch.eligibility.engine import ENGINE_KIND, engine_version
from boardwatch.eligibility.resolve import POSTING_LOCATION, recorded_countries
from boardwatch.rank.location_gate import resolve_countries
from boardwatch.store.tables import (
    eligibility_evaluations,
    eligibility_inputs,
    eligibility_requirements,
    eligibility_support,
    posting_versions,
    postings,
)


def countries_of(locations: object) -> frozenset[str]:
    """The ISO-3 countries a stored `postings.locations_json` names; empty when none can be read."""
    if not isinstance(locations, list):
        return frozenset()
    return resolve_countries([item for item in locations if isinstance(item, str)])


def reversion_moved_postings(
    conn: Connection, *, profile_hash: str, rules_hash: str, now: datetime
) -> int:
    """Append a version for each open posting whose current verdict read other countries."""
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
            postings.c.status == "open",
            ~newer,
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
                    literal(now, posting_versions.c.captured_at.type),
                    literal("backfill_original"),
                ).where(posting_versions.c.id == version_id),
            )
        )
    return len(moved)
