"""Leads that are one ad posted under many employer names: a likely fake employer.

A ring of fake employers posts one ad on an aggregator under a new company name every two or three
days, in the same city with the same text, to collect résumés. Measured on the live store on
2026-12-23 over 1,130,856 different ad texts, open and closed: an identical text of 1,000 or more
characters under five or more employer names was found 3 times, all three such rings (23, 17 and
7 names, each ring in one city; 44 of the 47 ads had been delivered as good entry-level jobs). The
nearest honest group is one employer written 4 ways.

A lead is held when all of this is true:

* its company row belongs to an aggregator, a provider outside `PROVIDER_NAMES`. A job on an
  employer's own board is that employer's job, whoever copies its text;
* its text is carried (`postings.content_hash`) by postings IN THE SAME CITY under at least
  `MIN_EMPLOYERS` different employer names, compared by `normalize_company` so that one employer
  written two ways counts once. Five branches of one franchise may honestly share a text, each in
  a city of its own; a lead that names no city is never held. A name that normalizes to nothing
  names nobody and is not counted. Closed postings count, because a ring's older names are taken
  down as new ones appear;
* its current text is at least `MIN_TEXT` characters. A short placeholder such as "description not
  available" is shared by hundreds of real jobs.

It holds, and never decides: there is no verdict and nothing is stored. **The drain is that every
read asks again**, so a held lead comes back by itself when its text changes or the other names
stop carrying it.
"""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import Connection, select

from boardwatch.core.normalize import normalize_company
from boardwatch.providers.registry import PROVIDER_NAMES
from boardwatch.rank.same_place import shares_city
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.tables import companies, postings

#: How many different employer names one text must be under. Honest text reaches four.
MIN_EMPLOYERS = 5

#: The shortest text that says anything about who wrote it. See the module docstring.
MIN_TEXT = 1000


def shared_ad_posting_ids(conn: Connection, posting_ids: Collection[int]) -> set[int]:
    """Which of `posting_ids` are aggregator ads whose text is under many names in one city."""
    leads: dict[int, tuple[str, object]] = {}
    for chunk in id_chunks(sorted(posting_ids)):
        for row in conn.execute(
            select(postings.c.id, postings.c.content_hash, postings.c.locations_json)
            .join(companies, postings.c.company_id == companies.c.id)
            .where(
                postings.c.id.in_(chunk),
                # Asked first: it is on the same row, and it keeps the placeholders that hundreds
                # of postings share out of the read below.
                postings.c.body_trimmed_len >= MIN_TEXT,
                companies.c.provider.not_in(sorted(PROVIDER_NAMES)),
            )
        ):
            leads[int(row.id)] = (str(row.content_hash), row.locations_json)
    carriers: dict[str, list[tuple[str, object]]] = {}
    for hashes in id_chunks(sorted({text for text, _place in leads.values()})):
        for row in conn.execute(
            select(postings.c.content_hash, companies.c.name, postings.c.locations_json)
            .join(companies, postings.c.company_id == companies.c.id)
            .where(postings.c.content_hash.in_(hashes))
        ):
            if name := normalize_company(str(row.name)):
                carriers.setdefault(str(row.content_hash), []).append((name, row.locations_json))
    crowded = {
        text: under
        for text, under in carriers.items()
        if len({name for name, _place in under}) >= MIN_EMPLOYERS
    }
    return {
        posting_id
        for posting_id, (text, place) in leads.items()
        if len({name for name, other in crowded.get(text, ()) if shares_city(place, other)})
        >= MIN_EMPLOYERS
    }
