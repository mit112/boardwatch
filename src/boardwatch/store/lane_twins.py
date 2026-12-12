"""Which lane postings are copies of a lane posting that has no location, and which `cross_host`
twins are provably different openings. Both feed the delivery holds in `cli/top_cmd.py` and say
nothing to the dedup identities (D-494)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, Select, select

from boardwatch.core.near_duplicate import (
    PostingEvidence,
    body_pay_figures,
    distinguishing_evidence,
)
from boardwatch.core.normalize import normalize_company, normalize_title
from boardwatch.core.posting_identity import normalized_locations
from boardwatch.core.text_overlap import body_overlap
from boardwatch.providers.registry import PROVIDER_NAMES
from boardwatch.store.identity_queries import load_near_duplicate_evidence
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.tables import companies, postings

# Measured on the labeled pairs of 2026-12-11: at this overlap 96 pairs matched and all 96 were the
# same job; with no overlap asked for, 9 of 108 were not.
MIN_BODY_OVERLAP = 0.8

# An aggregator rounds pay ($99,500 for $99,400), so ends this close are one figure.
PAY_TOLERANCE = 0.02


def proven_different(a: PostingEvidence, b: PostingEvidence) -> bool:
    """Whether two copies in one `cross_host` group are provably two openings: pay ranges whose low
    AND high ends both differ, or years bars with nothing in common.

    Measured on the labeled held pairs of 2026-12-11 in the queue: pay separated 28 different jobs
    and 2 copies of one job, years 2 and 0. Two requisition numbers are not proof: on the same
    pairs they would have released 15 copies for 7 different jobs, and identical text under two
    requisition ids is one job (D-757)."""
    left, right = body_pay_figures(a.body_text), body_pay_figures(b.body_text)
    if left and right and _apart(min(left), min(right)) and _apart(max(left), max(right)):
        return True
    return "experience_years" in distinguishing_evidence(a, b)


def _apart(x: int, y: int) -> bool:
    return abs(x - y) > PAY_TOLERANCE * max(x, y)


@dataclass(frozen=True)
class LanePosting:
    posting_id: int
    key: tuple[str, str]  # normalized company name and title
    located: bool


def _lane_postings() -> Select[Any]:
    return (
        select(postings.c.id, postings.c.title, postings.c.locations_json, companies.c.name)
        .join(companies, companies.c.id == postings.c.company_id)
        .where(companies.c.provider.not_in(tuple(PROVIDER_NAMES)))
    )


def _read(row: Any) -> LanePosting:
    return LanePosting(
        posting_id=int(row.id),
        key=(normalize_company(str(row.name)), normalize_title(str(row.title))),
        located=normalized_locations(row.locations_json) is not None,
    )


def lane_postings(conn: Connection, posting_ids: Iterable[int]) -> dict[int, LanePosting]:
    """The named postings that sit on a lane company; a board posting is absent."""
    out: dict[int, LanePosting] = {}
    for chunk in id_chunks(sorted(set(posting_ids))):
        for row in conn.execute(_lane_postings().where(postings.c.id.in_(chunk))):
            out[int(row.id)] = _read(row)
    return out


def open_copies(
    conn: Connection, holders: Iterable[LanePosting]
) -> dict[int, tuple[int, ...]]:
    """Open lane posting -> the holders it may be a location-less copy of: same company, same
    title, and at least one of the two without a location. `is_copy` still has to agree."""
    by_key: dict[tuple[str, str], list[LanePosting]] = defaultdict(list)
    for holder in holders:
        by_key[holder.key].append(holder)
    if not by_key:
        return {}
    names = {name for name, _ in by_key}
    company_ids = [
        int(row.id)
        for row in conn.execute(
            select(companies.c.id, companies.c.name).where(
                companies.c.provider.not_in(tuple(PROVIDER_NAMES))
            )
        )
        if normalize_company(str(row.name)) in names
    ]
    out: dict[int, tuple[int, ...]] = {}
    for chunk in id_chunks(company_ids):
        rows = conn.execute(
            _lane_postings().where(
                postings.c.status == "open", postings.c.company_id.in_(chunk)
            )
        )
        for row in rows:
            copy = _read(row)
            found = tuple(
                holder.posting_id
                for holder in by_key.get(copy.key, ())
                if holder.posting_id != copy.posting_id and not (holder.located and copy.located)
            )
            if found:
                out[copy.posting_id] = found
    return out


def is_copy(a: PostingEvidence, b: PostingEvidence) -> bool:
    return body_overlap(a.body_text, b.body_text) >= MIN_BODY_OVERLAP and not proven_different(a, b)


def evidence_for(
    conn: Connection, pairs: Mapping[int, Iterable[int]]
) -> dict[int, PostingEvidence]:
    """The evidence of every posting named on either side of `pairs`."""
    wanted = {*pairs, *(other for others in pairs.values() for other in others)}
    return {e.posting_id: e for e in load_near_duplicate_evidence(conn, sorted(wanted))}
