"""Leads that are one ad posted under many employer names: a likely fake employer.

A ring of fake employers posts one ad on an aggregator under a new company name every two or three
days, in the same city with the same text, to collect résumés. Measured on the live store on
2026-12-23 over 1,130,856 different ad texts, open and closed: an identical text of 1,000 or more
characters under five or more employer names was found 3 times, all three such rings (23, 17 and
7 names; 44 of the 47 ads had been delivered as good entry-level jobs). The nearest honest group
is one employer written 4 ways.

A lead is held when all of this is true:

* its company row belongs to an aggregator, a provider outside `PROVIDER_NAMES`. A job on an
  employer's own board is that employer's job, whoever copies its text;
* its text is carried (`postings.content_hash`) by postings under at least `MIN_EMPLOYERS`
  different employer names, compared by `normalize_company` so that one employer written two ways
  counts once. A name that normalizes to nothing names nobody and is not counted. Closed postings
  count, because a ring's older names are taken down as new ones appear;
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
from boardwatch.store.param_chunks import id_chunks
from boardwatch.store.tables import companies, postings

#: How many different employer names one text must be under. Honest text reaches four.
MIN_EMPLOYERS = 5

#: The shortest text that says anything about who wrote it. See the module docstring.
MIN_TEXT = 1000


def shared_ad_posting_ids(conn: Connection, posting_ids: Collection[int]) -> set[int]:
    """Which of `posting_ids` are aggregator ads whose text is under many employer names."""
    hash_of: dict[int, str] = {}
    for chunk in id_chunks(sorted(posting_ids)):
        for row in conn.execute(
            select(postings.c.id, postings.c.content_hash)
            .join(companies, postings.c.company_id == companies.c.id)
            .where(
                postings.c.id.in_(chunk),
                # Asked first: it is on the same row, and it keeps the placeholders that hundreds
                # of postings share out of the read below.
                postings.c.body_trimmed_len >= MIN_TEXT,
                companies.c.provider.not_in(sorted(PROVIDER_NAMES)),
            )
        ):
            hash_of[int(row.id)] = str(row.content_hash)
    shared: set[str] = set()
    for hashes in id_chunks(sorted(set(hash_of.values()))):
        names: dict[str, set[str]] = {}
        for row in conn.execute(
            select(postings.c.content_hash, companies.c.name)
            .join(companies, postings.c.company_id == companies.c.id)
            .where(postings.c.content_hash.in_(hashes))
        ):
            if name := normalize_company(str(row.name)):
                names.setdefault(str(row.content_hash), set()).add(name)
        shared.update(h for h, under in names.items() if len(under) >= MIN_EMPLOYERS)
    return {posting_id for posting_id, text in hash_of.items() if text in shared}
