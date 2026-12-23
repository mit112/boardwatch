"""Record the employer's own posting as a lane copy's application destination (D-689).

A lane posting (LinkedIn, Indeed, the job-apps lane, any provider outside the registry) is often
only a wrapper around a posting the store already holds from the employer's own board. This step
finds that posting with no browser and no model, and records its URL through
`record_application_destination`, so the lead is delivered with a link that can be applied to and
with the requisition key the duplicate holds read (D-654, D-655, D-677).

**The rule (version 1).** All three must hold, and the answer must be unique:

1. *Company.* The lane company's name equals a watched registry-provider company's, by the first
   of: `normalize_company` equality; equality after trailing generic words are removed; the
   name's letters and digits equal the company's slug. A name with fewer than three letters or
   digits never matches.
2. *Title.* `postings.normalized_title` equality, with year tokens dropped.
3. *Place.* Among that company's OPEN postings with that title, exactly one shares a city with
   the lane posting, or is remote when the lane posting is remote. None or several: no write.

**By the text, when that finds none (version 1t, D-802).** A name written another way ("HPE" on the
board, "Hewlett Packard Enterprise | HPE" on the lane) never passes rule 1, and neither does an
agency's repost. For what is left the job's own text decides, whatever name each side carries: the
same words in the title, a place that can be the same, and at least 90% of the same text
(`store/lane_twins.text_copies`). Several such postings are one job published twice, so the
closest is taken.

**What it refuses.** A lane posting that already names a different requisition in its own URL
(`requisition_key`) is a different opening, whatever its title and city say. A posting that
already has a destination is never touched, so a browser-verified link always wins and a second
run writes nothing.

Measured precision is in D-689: the rule is right for most matches, not all, and a wrong match
puts the employer's other opening behind the same requisition hold as this one.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Row, select

from boardwatch.core.normalize import normalize_company
from boardwatch.lanes.dereference import posting_requisition_key
from boardwatch.providers.registry import PROVIDER_NAMES
from boardwatch.rank.same_place import is_remote, shares_city
from boardwatch.store.application_destinations import (
    InvalidApplicationDestinationError,
    record_application_destination,
)
from boardwatch.store.lane_twins import text_copies, title_words
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.queries import jobapps_employer_url, open_as_filter
from boardwatch.store.tables import application_destinations, companies, postings

EVIDENCE_PREFIX = "local-twin:v1:"
TEXT_EVIDENCE_PREFIX = "local-twin:v1t:"

# Words a lane writes after an employer's name and the employer's board does not, or the reverse.
# Trailing only, and only as a second attempt after plain equality found nothing.
_GENERIC_TAIL = frozenset({"company", "group", "solutions", "technologies", "holdings", "labs"})
_MIN_NAME_CHARS = 3
_NON_ALNUM = re.compile(r"[^a-z0-9]")
_YEAR = re.compile(r"\b20\d\d\b")
_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class TwinMatch:
    posting_id: int
    twin_posting_id: int
    url: str
    source_url: str
    evidence: str = EVIDENCE_PREFIX


@dataclass(frozen=True)
class TwinReport:
    """What one pass did. `considered` is lane postings with no destination, not all the ids."""

    considered: int = 0
    company_matched: int = 0
    written: int = 0
    #: posting id -> the link this pass wrote for it. The funnel needs the ids, not the count:
    #: a link written after the ranker classified a lead changes that lead's route (D-683).
    links: Mapping[int, str] = field(default_factory=dict)


def _without_generic_tail(name: str) -> str:
    words = name.split()
    while words and words[-1] in _GENERIC_TAIL:
        words.pop()
    return " ".join(words)


def _long_enough(key: str) -> bool:
    return len(_NON_ALNUM.sub("", key)) >= _MIN_NAME_CHARS


def _title_key(normalized_title: str) -> str:
    return _WS.sub(" ", _YEAR.sub(" ", normalized_title)).strip()


class _DirectCompanies:
    """The watched registry-provider companies, indexed the three ways a lane name may match."""

    def __init__(self, rows: Iterable[tuple[int, str, str]]) -> None:
        self._by_name: dict[str, list[int]] = {}
        self._by_trimmed: dict[str, list[int]] = {}
        self._by_slug: dict[str, list[int]] = {}
        for company_id, name, slug in rows:
            key = normalize_company(name)
            self._by_name.setdefault(key, []).append(company_id)
            self._by_trimmed.setdefault(_without_generic_tail(key), []).append(company_id)
            self._by_slug.setdefault(slug.lower(), []).append(company_id)

    def matching(self, lane_name: str) -> tuple[int, ...]:
        key = normalize_company(lane_name)
        attempts: tuple[tuple[str, Mapping[str, list[int]]], ...] = (
            (key, self._by_name),
            (_without_generic_tail(key), self._by_trimmed),
            (_NON_ALNUM.sub("", lane_name.lower()), self._by_slug),
        )
        for candidate, index in attempts:
            if _long_enough(candidate) and candidate in index:
                return tuple(index[candidate])
        return ()


def _lane_wrappers(
    conn: Connection, posting_ids: Sequence[int], *, exclude_job_ids: Collection[int]
) -> list[Row[Any]]:
    """Lane-provider open postings with no destination, one read per id chunk."""
    wrappers: list[Row[Any]] = []
    for chunk in id_chunks(sorted(set(posting_ids))):
        wrappers += conn.execute(
            select(
                postings.c.id, postings.c.url, postings.c.normalized_title,
                postings.c.locations_json, postings.c.remote_policy, companies.c.name,
                postings.c.job_id, jobapps_employer_url().label("employer_url"),
            )
            .join(companies, companies.c.id == postings.c.company_id)
            .where(
                postings.c.id.in_(chunk),
                postings.c.status == "open",
                postings.c.url.is_not(None),
                companies.c.provider.not_in(PROVIDER_NAMES),
                ~select(application_destinations.c.posting_id)
                .where(application_destinations.c.posting_id == postings.c.id)
                .exists(),
            )
        ).all()
    return [row for row in wrappers if row.job_id not in exclude_job_ids]


def _direct_index(conn: Connection) -> _DirectCompanies:
    return _DirectCompanies(
        (int(row.id), str(row.name), str(row.slug))
        for row in conn.execute(
            select(companies.c.id, companies.c.name, companies.c.slug).where(
                companies.c.watched.is_(True), companies.c.provider.in_(PROVIDER_NAMES)
            )
        )
    )


TwinRow = tuple[int, str, object, str, str]


def _postings_by_company_title(
    conn: Connection,
    company_ids: Collection[int],
    *,
    statuses: tuple[str, ...] | None,
    require_url: bool = True,
) -> dict[tuple[int, str], list[TwinRow]]:
    """The matched employers' postings, by (company, title key).

    `statuses=None` keeps every status, which the closed-twin rule needs: an open twin means the
    employer relisted and the wrapper is not dead, so it must be visible rather than filtered.
    `require_url=False` lets the closed-twin rule SEE a twin this pairing leaves no link to use
    (its URL is null): such a twin still counts for "exactly one place match", and hiding it would
    queue a wrapper that has two.
    """
    conditions = [postings.c.company_id.in_(chunk) for chunk in id_chunks(sorted(company_ids))]
    if not conditions:
        return {}
    rows: dict[tuple[int, str], list[TwinRow]] = {}
    for chunk in id_chunks(sorted(company_ids)):
        for row in conn.execute(
            select(
                postings.c.id, postings.c.company_id, postings.c.normalized_title,
                postings.c.url, postings.c.locations_json, postings.c.remote_policy,
                postings.c.status,
            ).where(
                postings.c.company_id.in_(chunk),
                *( [postings.c.url.is_not(None)] if require_url else [] ),
                *( [] if statuses is None else [postings.c.status.in_(statuses)] ),
            )
        ):
            rows.setdefault(
                (int(row.company_id), _title_key(str(row.normalized_title))), []
            ).append(
                (
                    int(row.id), str(row.url or ""), row.locations_json,
                    str(row.remote_policy), str(row.status),
                )
            )
    return rows


def _place_matches(
    row: Row[Any],
    company_ids: Sequence[int],
    by_company_title: Mapping[tuple[int, str], list[TwinRow]],
) -> list[TwinRow]:
    """The twins that share this wrapper's city, or are both remote."""
    title = _title_key(str(row.normalized_title))
    if not title:
        return []
    remote = is_remote(str(row.remote_policy), row.locations_json)
    return [
        twin
        for company_id in company_ids
        for twin in by_company_title.get((company_id, title), ())
        if shares_city(row.locations_json, twin[2])
        or (remote and is_remote(twin[3], twin[2]))
    ]


def find_local_twins(
    conn: Connection, posting_ids: Sequence[int], *, exclude_job_ids: Collection[int] = ()
) -> tuple[list[TwinMatch], int, int]:
    """(matches, lane postings considered, of those with a company match). Reads only.

    `exclude_job_ids` are jobs the owner has already applied to. A destination gives a posting
    its twin's requisition key, and an applied requisition holds every copy for good, so a wrong
    match there would hide another opening permanently; an unapplied one drains when its holder
    closes.
    """
    wrappers = _lane_wrappers(conn, posting_ids, exclude_job_ids=exclude_job_ids)
    if not wrappers:
        return [], 0, 0
    direct = _direct_index(conn)
    company_ids = {row.id: direct.matching(str(row.name)) for row in wrappers}
    # One read of the matched employers' open postings, by company, through `ix_postings_corpus`.
    by_company_title = _postings_by_company_title(
        conn,
        {cid for ids in company_ids.values() for cid in ids},
        statuses=("open",),
        require_url=True,
    )

    matches: list[TwinMatch] = []
    unmatched: list[Row[Any]] = []
    for row in wrappers:
        # The lane posting's own URL may already name a requisition. The same one needs no
        # link; a different one is a different opening with the same title in the same city.
        if posting_requisition_key(str(row.url), row.employer_url) is not None:
            continue
        same_place = _place_matches(row, company_ids[row.id], by_company_title)
        if len(same_place) != 1:
            unmatched.append(row)
            continue
        twin_id, twin_url, _, _, _ = same_place[0]
        matches.append(TwinMatch(int(row.id), twin_id, twin_url, str(row.url)))
    matches += _text_twins(conn, unmatched, company_ids, by_company_title)
    return matches, len(wrappers), sum(1 for row in wrappers if company_ids[row.id])


def _text_twins(
    conn: Connection,
    wrappers: Sequence[Row[Any]],
    company_ids: Mapping[int, tuple[int, ...]],
    by_company_title: Mapping[tuple[int, str], list[TwinRow]],
) -> list[TwinMatch]:
    """The employer's posting for each lane copy the names could not place (version 1t).

    Asked about: every open employer posting with exactly this title, and the matched employer's
    postings whose title holds the same words in another order.
    """
    boards: dict[int, str] = {}
    for chunk in id_chunks(sorted({str(row.normalized_title) for row in wrappers})):
        for found in conn.execute(
            select(postings.c.id, postings.c.url)
            .join(companies, companies.c.id == postings.c.company_id)
            .where(
                # One pass over the table: `status` as an index term walks every open row (100 s).
                open_as_filter(),
                postings.c.normalized_title.in_(chunk),
                postings.c.url.is_not(None),
                companies.c.provider.in_(PROVIDER_NAMES),
            )
        ):
            boards[int(found.id)] = str(found.url)
    wanted = {
        (company_id, title_words(str(row.normalized_title)))
        for row in wrappers
        for company_id in company_ids[row.id]
    }
    for (company_id, title), twins in by_company_title.items():
        if (company_id, title_words(title)) in wanted:
            boards.update((twin[0], twin[1]) for twin in twins)
    copies = text_copies(conn, [int(row.id) for row in wrappers], boards)
    return [
        TwinMatch(int(row.id), twin, boards[twin], str(row.url), TEXT_EVIDENCE_PREFIX)
        for row in wrappers
        for twin in copies.get(int(row.id), ())[:1]
    ]


def find_closed_twin_wrappers(
    conn: Connection,
    posting_ids: Sequence[int],
    *,
    exclude_job_ids: Collection[int] = (),
) -> tuple[int, ...]:
    """Lane wrappers whose ONLY place-matching twin is CLOSED, for the death probe (D-691).

    The same company/title/city rule as `find_local_twins`, asked of every status. Exactly one
    place match that is closed is a suspicion, never a close: an employer reposts under a new
    requisition, so the wrapper may be a live opening whose old twin simply retired. What this
    returns is the queue of postings the existing liveness/death probe should ask about FIRST,
    and only that probe's own evidence can close one.

    An OPEN place match means the employer relisted; that is the local-twin writer's case, not
    this one, so a wrapper with any open twin is not returned. A wrapper whose own URL already
    names a requisition is refused for the reason `find_local_twins` states: it is a different
    opening, whatever the title and city say.
    """
    wrappers = _lane_wrappers(conn, posting_ids, exclude_job_ids=exclude_job_ids)
    if not wrappers:
        return ()
    direct = _direct_index(conn)
    company_ids = {row.id: direct.matching(str(row.name)) for row in wrappers}
    # Both statuses, so the `(status, company_id, ...)` index answers the seek; a URL is not
    # required, because a twin with no URL still makes the "exactly one" answer what it is.
    by_company_title = _postings_by_company_title(
        conn,
        {cid for ids in company_ids.values() for cid in ids},
        statuses=("open", "closed"),
        require_url=False,
    )
    queued: list[int] = []
    for row in wrappers:
        same_place = _place_matches(row, company_ids[row.id], by_company_title)
        if len(same_place) != 1 or same_place[0][4] != "closed":
            continue
        if posting_requisition_key(str(row.url), row.employer_url) is not None:
            continue
        queued.append(int(row.id))
    return tuple(sorted(queued))


def record_local_twins(
    conn: Connection,
    posting_ids: Sequence[int],
    *,
    now: datetime,
    exclude_job_ids: Collection[int] = (),
) -> TwinReport:
    """Write a destination for every lane posting in `posting_ids` with exactly one twin."""
    matches, considered, company_matched = find_local_twins(
        conn, posting_ids, exclude_job_ids=exclude_job_ids
    )
    links: dict[int, str] = {}
    for match in matches:
        try:
            if record_application_destination(
                conn,
                posting_id=match.posting_id,
                url=match.url,
                source_url=match.source_url,
                evidence_ref=f"{match.evidence}{match.twin_posting_id}",
                verified_at=now,
            ):
                links[match.posting_id] = match.url
        except InvalidApplicationDestinationError:
            continue  # the twin's stored URL is not one a destination may hold
    return TwinReport(
        considered=considered, company_matched=company_matched, written=len(links), links=links
    )
